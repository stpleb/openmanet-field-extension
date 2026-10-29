"""Self-recovery for OpenMANET nodes, written from the behavior notes in
audit 2026-10-04, part 6. One procd instance
("recovery") runs these on their own timers:

  reboot log      every boot: was the last shutdown clean, a watchdog, or unexpected?
  HaLow watchdog  every 5 min: the Morse chip must answer; 3 misses -> reboot (budgeted)
  peer watchdog   HaLow peers seen this boot, then none for 20 min: reboot (same budget).
                  A node that never had a peer is left alone.
  MCS latch       every 60 s: a strong HaLow peer stuck at the lowest rate is re-joined
  link check      per mesh link: 5 pings through batman; report-only unless allowed to kick
  link demote     every 2 s: a weak 2.4 GHz mesh link is made unattractive to batman
  mesh guard      mesh_fwding must stay 0 on every mesh interface
  traffic shaping AIMD ceiling on bat0 from neighbor round trips (off until tested)
  uplink switch   every 15 s: batman gateway server while this node's own uplink reaches the
                  internet, client otherwise, so every node with a cable shares it and none
                  announces internet it does not have

Each part can be turned off with /etc/field-extensions/state/recovery-<name> = 0, and the
status is written to /tmp/field-recovery.json for the web page.
"""
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

STATE = Path('/etc/field-extensions/state')
STATUS_FILE = Path('/tmp/field-recovery.json')
HEARTBEAT, CLEAN, REBOOT_LOG, BUDGET = 'heartbeat.json', 'clean-shutdown.json', 'reboot-log.txt', 'watchdog-reboots.json'
DEFAULTS = {'radio-watchdog': 1, 'peer-watchdog': 1, 'mcs-latch': 1, 'link-check': 1, 'link-kick': 0, 'link-demote': 1,
            'mesh-guard': 1, 'qos': 0, 'uplink-switch': 1}
SETUP_GRACE_S = 300
REBOOT_BUDGET = (2, 6 * 3600)          # at most 2 watchdog reboots in 6 hours


def run(argv, timeout=10):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False, ''


def uptime():
    try:
        return float(Path('/proc/uptime').read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return 'unknown'


# ---- radio adapter: the few iw / morse_cli / batctl reads every part shares ----
def parse_stations(text):
    """`iw dev X station dump` -> [{mac, inactive_ms, signal_avg, expected_kbps, connected_s, estab}]."""
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r'^Station ([0-9a-f:]{17})', line.strip())
        if m:
            cur = {'mac': m.group(1), 'inactive_ms': None, 'signal_avg': None, 'expected_kbps': None,
                   'connected_s': None, 'estab': False}
            out.append(cur)
            continue
        if cur is None or ':' not in line:
            continue
        key, _, value = line.strip().partition(':')
        key, value = key.strip().lower(), value.strip()
        num = re.match(r'^(-?\d+(?:\.\d+)?)', value)
        if key == 'inactive time' and num:
            cur['inactive_ms'] = float(num.group(1))
        elif key == 'signal avg' and num:
            cur['signal_avg'] = float(num.group(1))
        elif key == 'expected throughput' and num:
            cur['expected_kbps'] = float(num.group(1)) * (1000 if 'mbps' in value.lower() else 1)
        elif key == 'connected time' and num:
            cur['connected_s'] = float(num.group(1))
        elif key == 'mesh plink':
            cur['estab'] = value.upper().startswith('ESTAB')
    return out


def halow_width(text):
    m = re.search(r'(?:Operating )?Bandwidth[^\d]*(\d+)\s*MHz', text, re.I)
    return int(m.group(1)) if m else None


class Adapter:
    def __init__(self, halow, runner=run):
        self.halow, self.run = halow, runner

    def channel(self):
        if not self.halow:
            return False, ''
        return self.run(['morse_cli', '-i', self.halow, 'channel'])

    def stations(self, iface):
        ok, text = self.run(['iw', 'dev', iface, 'station', 'dump'])
        return parse_stations(text) if ok else []

    def station_del(self, iface, mac):
        return self.run(['iw', 'dev', iface, 'station', 'del', mac])[0]

    def hardifs(self):
        ok, text = self.run(['batctl', 'if'])
        return [line.split(':')[0].strip() for line in text.splitlines() if 'active' in line] if ok else []

    def mesh_ifaces(self):
        ok, text = self.run(['iw', 'dev'])
        out, name = [], None
        for line in text.splitlines():
            m = re.match(r'^\s*Interface (\S+)', line)
            if m:
                name = m.group(1)
            elif name and re.match(r'^\s*type mesh point', line):
                out.append(name)
        return out if ok else []


# ---- reboot log ----
class RebootLog:
    def __init__(self, state=STATE, clock=time.time, up=uptime, boot=boot_id):
        self.dir, self.clock, self.up, self.boot = Path(state), clock, up, boot
        self.last = None

    def _read(self, name):
        try:
            return json.loads((self.dir / name).read_text())
        except (OSError, ValueError):
            return None

    def classify(self):
        """Once per boot: how did the previous one end?"""
        hb, clean = self._read(HEARTBEAT), self._read(CLEAN)
        if hb is None or hb.get('boot') == self.boot():
            return None    # first start ever, or only the service restarted
        if clean and clean.get('boot') == hb.get('boot') and hb.get('uptime', 0) <= clean.get('uptime', 0) + 120:
            kind = 'clean (%s)' % clean.get('why', 'shutdown')
        elif clean and clean.get('boot') == hb.get('boot') and clean.get('why', '').startswith('watchdog'):
            kind = clean['why']
        elif hb.get('uptime', 0) < 360:
            kind = 'probable watchdog or power loss (up only %d s)' % hb.get('uptime', 0)
        else:
            kind = 'unexpected (power loss or crash)'
        line = '%s %s up %ds' % (time.strftime('%Y-%m-%d %H:%M', time.localtime(hb.get('time', 0))), kind,
                                 hb.get('uptime', 0))
        try:
            lines = (self.dir / REBOOT_LOG).read_text().splitlines()
        except OSError:
            lines = []
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / REBOOT_LOG).write_text('\n'.join((lines + [line])[-100:]) + '\n')
        self.last = line
        return line

    def heartbeat(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (HEARTBEAT + '.tmp')
        tmp.write_text(json.dumps({'boot': self.boot(), 'uptime': int(self.up()), 'time': int(self.clock())}))
        tmp.replace(self.dir / HEARTBEAT)

    def recent(self, n=5):
        try:
            return (self.dir / REBOOT_LOG).read_text().splitlines()[-n:]
        except OSError:
            return []


def mark_clean(why, state=STATE, overwrite=True):
    """Called before a planned shutdown or reboot (init stop, safe shutdown, watchdog).
    overwrite=False (the init stop) keeps a more specific reason already written this boot,
    such as "button long press", instead of replacing it with "shutdown or restart"."""
    try:
        Path(state).mkdir(parents=True, exist_ok=True)
        if not overwrite:
            try:
                if json.loads((Path(state) / CLEAN).read_text()).get('boot') == boot_id():
                    return
            except (OSError, ValueError, AttributeError):
                pass
        (Path(state) / CLEAN).write_text(json.dumps({'boot': boot_id(), 'uptime': int(uptime()), 'why': why}))
    except OSError:
        pass


# ---- HaLow watchdog ----
class RadioWatchdog:
    EVERY_S, RETRY_S, MISSES = 300, 60, 3

    def __init__(self, adapter, reboot, state=STATE, clock=time.time, up=uptime):
        self.a, self.reboot, self.dir, self.clock, self.up = adapter, reboot, Path(state), clock, up
        self.misses, self.next_at, self.note = 0, 0.0, None

    def busy(self):
        return any(Path(p).exists() for p in ('/tmp/sysupgrade.img', '/tmp/firmware.bin', '/tmp/field-upgrade.lock'))

    def budget_left(self):
        try:
            times = json.loads((self.dir / BUDGET).read_text())
        except (OSError, ValueError):
            times = []
        now = self.clock()
        times = [t for t in times if now - t < REBOOT_BUDGET[1]]
        return times, len(times) < REBOOT_BUDGET[0]

    def tick(self):
        now = self.clock()
        if now < self.next_at or not self.a.halow or self.up() < SETUP_GRACE_S or self.busy():
            return
        ok, text = self.a.channel()
        if ok and 'Operating Frequency' in text:
            self.misses, self.next_at, self.note = 0, now + self.EVERY_S, 'HaLow radio answering'
            return
        self.misses += 1
        self.next_at = now + self.RETRY_S
        self.note = 'HaLow radio not answering (%d of %d)' % (self.misses, self.MISSES)
        if self.misses < self.MISSES:
            return
        times, ok_to_reboot = self.budget_left()
        if not ok_to_reboot:
            self.note = 'HaLow radio not answering; reboot skipped (2 watchdog reboots in the last 6 hours)'
            self.next_at = now + self.EVERY_S
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / BUDGET).write_text(json.dumps(times + [int(now)]))
        mark_clean('watchdog: HaLow radio stopped answering', self.dir)
        self.note = 'Rebooting: HaLow radio stopped answering'
        self.reboot()


# ---- HaLow peer watchdog ----
class PeerWatchdog:
    """The radio can answer while its mesh is dead (Node02 2026-10-13: after a Wi-Fi restart
    its HaLow never re-peered with Node01 and the chip watchdog saw nothing wrong).
    Recovery is a reboot, not a Wi-Fi reload: a remote Wi-Fi restart is what left Node02
    half-stuck (AP gone, clean shutdown hung)."""
    EVERY_S, LOST_S = 60, 1200

    def __init__(self, adapter, halow_peers, reboot, state=STATE, clock=time.time, up=uptime):
        self.a, self.peers, self.reboot, self.dir, self.clock, self.up = \
            adapter, halow_peers, reboot, Path(state), clock, up
        self.had_peer, self.lost_at, self.next_at, self.note = False, None, 0.0, None

    def tick(self):
        now = self.clock()
        if now < self.next_at or not self.a.halow or self.up() < SETUP_GRACE_S:
            return
        self.next_at = now + self.EVERY_S
        if self.peers():
            self.had_peer, self.lost_at = True, None
            self.note = 'HaLow peers present'
            return
        if not self.had_peer:
            self.note = 'No HaLow peer yet this boot (nothing to recover)'
            return
        if self.lost_at is None:
            self.lost_at = now
        if now - self.lost_at < self.LOST_S:
            self.note = 'HaLow peers lost %d min ago' % ((now - self.lost_at) // 60)
            return
        times, ok = RadioWatchdog(self.a, None, self.dir, self.clock).budget_left()
        if not ok:
            self.note = 'HaLow peers still lost; reboot skipped (2 watchdog reboots in the last 6 hours)'
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / BUDGET).write_text(json.dumps(times + [int(now)]))
        mark_clean('watchdog: HaLow peers lost', self.dir)
        self.note = 'Rebooting: HaLow peers lost for 20 min'
        self.lost_at = now     # if the reboot does not happen, start over
        self.reboot()


# ---- MCS latch ----
class McsLatch:
    EVERY_S, SCANS, PEER_COOLDOWN_S, ANY_COOLDOWN_S = 60, 5, 1200, 300
    FLOOR_KBPS = {1: 350, 2: 1000, 4: 1600, 8: 1200}

    def __init__(self, adapter, clock=time.time, up=uptime):
        self.a, self.clock, self.up = adapter, clock, up
        self.count, self.kicked, self.last_kick, self.next_at, self.note = {}, {}, 0.0, 0.0, None

    def tick(self):
        now = self.clock()
        if now < self.next_at or not self.a.halow:
            return
        self.next_at = now + self.EVERY_S
        width = halow_width(self.a.channel()[1])
        floor = self.FLOOR_KBPS.get(width)
        stations = [s for s in self.a.stations(self.a.halow) if s['estab']]
        if floor is None:
            self.note = 'HaLow width unknown; not checking'
            return
        latched = set()
        for s in stations:
            if ((s['connected_s'] or 0) > 300 and s['signal_avg'] is not None and s['signal_avg'] > -68
                    and s['expected_kbps'] is not None and 0 < s['expected_kbps'] < floor):
                latched.add(s['mac'])
        self.count = {m: self.count.get(m, 0) + 1 for m in latched}
        self.note = ('%d strong peer(s) stuck at a low rate' % len(latched)) if latched else 'HaLow rates normal'
        for mac, n in self.count.items():
            if (n >= self.SCANS and len(stations) > 1 and self.up() > SETUP_GRACE_S
                    and now - self.last_kick >= self.ANY_COOLDOWN_S
                    and now - self.kicked.get(mac, 0) >= self.PEER_COOLDOWN_S):
                if self.a.station_del(self.a.halow, mac):
                    self.kicked[mac], self.last_kick, self.count[mac] = now, now, 0
                    self.note = 'Re-joined %s (stuck at a low rate)' % mac
                break


# ---- link check (report-only unless kicks are allowed) ----
TIMING = {1: (60, 20, 3, 500), 2: (45, 15, 3, 1000), 4: (30, 10, 2, 1000), 8: (30, 10, 2, 1000)}


def ping_loss(text):
    m = re.search(r'(\d+(?:\.\d+)?)% packet loss', text)
    return float(m.group(1)) if m else None


_ORIG = re.compile(r'^\s*\*\s+([0-9a-f:]{17})\s+[\d.]+s\s+\(\s*[\d.]+\)\s+([0-9a-f:]{17})\s+\[\s*([^\]\s]+)\s*\]')


def selected_routes(text):
    """`batctl o` -> {(nexthop, iface): [originators]} for the selected (*) routes."""
    groups = {}
    for line in text.splitlines():
        m = _ORIG.match(line)
        if m:
            groups.setdefault((m.group(2), m.group(3)), []).append(m.group(1))
    return groups


class LinkCheck:
    """One link = (next hop, interface). Every originator routed over it is pinged through
    batman (data frames, not just OGMs); the link fails only if all of them fail."""

    def __init__(self, adapter, kick_allowed, clock=time.time):
        self.a, self.kick_allowed, self.clock = adapter, kick_allowed, clock
        self.links, self.next_at, self.last_kick = {}, {}, 0.0

    def tick(self):
        now = self.clock()
        width = halow_width(self.a.channel()[1]) if self.a.halow else None
        every, suspect_every, timeout, _size = TIMING.get(width, (60, 15, 3, 500))
        ok, text = self.a.run(['batctl', 'o', '-n'])
        groups = selected_routes(text) if ok else {}
        for key in list(self.links):
            if key not in groups:
                self.links.pop(key)
        for key, targets in groups.items():
            link = self.links.setdefault(key, {'state': 'ok', 'fails': 0, 'loss': None})
            if now < self.next_at.get(key, 0):
                continue
            losses = []
            for orig in targets[:3]:
                _, out = self.a.run(['batctl', 'ping', '-c', '5', '-t', str(timeout), orig], timeout=5 * timeout + 5)
                losses.append(ping_loss(out))
            known = [x for x in losses if x is not None]
            loss = min(known) if known else None    # condemned only if every target fails
            link['loss'] = loss
            if loss is None:
                link['state'] = 'unknown'
            elif loss >= 90:
                link['state'], link['fails'] = 'fail', link['fails'] + 1
            elif loss >= 70:
                link['state'], link['fails'] = 'suspect', 0
            else:
                link['state'], link['fails'] = 'ok', 0
            self.next_at[key] = now + (suspect_every if link['state'] in ('suspect', 'fail') else every)
        failing = [k for k, l in self.links.items() if l['state'] == 'fail']
        local_fault = len(self.links) >= 3 and len(failing) >= len(self.links) / 2
        for key in failing:
            link = self.links[key]
            if self.kick_allowed() and not local_fault and link['fails'] >= 3 and now - self.last_kick >= 120:
                if self.a.station_del(key[1], key[0]):
                    self.last_kick, link['fails'], link['kicked'] = now, 0, int(now)
        return {'links': [{'next_hop': k[0], 'iface': k[1], **v} for k, v in self.links.items()],
                'local_fault': local_fault}


# ---- link demote (2.4 GHz mesh weaker than HaLow) ----
class LinkDemote:
    WEAK, GOOD, WEAK_POLLS, GOOD_POLLS, DWELL_S = -82, -75, 3, 5, 30

    def __init__(self, adapter, clock=time.time):
        self.a, self.clock = adapter, clock
        self.state = {}   # iface -> {'demoted', 'weak', 'good', 'since'}

    def tick(self):
        now = self.clock()
        for iface in self.a.hardifs():
            if iface == self.a.halow:
                continue
            st = self.state.setdefault(iface, {'demoted': self._current(iface), 'weak': 0, 'good': 0, 'since': 0.0})
            peers = [s for s in self.a.stations(iface) if s['estab'] and (s['inactive_ms'] or 0) <= 15000
                     and s['signal_avg'] is not None]
            best = max((s['signal_avg'] for s in peers), default=None)
            if best is None:
                continue
            st['weak'] = st['weak'] + 1 if best < self.WEAK else 0
            st['good'] = st['good'] + 1 if best >= self.GOOD else 0
            if now - st['since'] < self.DWELL_S:
                continue
            if not st['demoted'] and st['weak'] >= self.WEAK_POLLS:
                if self.a.run(['batctl', 'hardif', iface, 'throughput_override', '1mbit'])[0]:
                    st.update(demoted=True, since=now)
            elif st['demoted'] and st['good'] >= self.GOOD_POLLS:
                if self.a.run(['batctl', 'hardif', iface, 'throughput_override', '0'])[0]:
                    st.update(demoted=False, since=now)
        return {k: v['demoted'] for k, v in self.state.items()}

    def _current(self, iface):
        ok, text = self.a.run(['batctl', 'hardif', iface, 'throughput_override'])
        return ok and text.strip() not in ('', '0', '0.0 Mbit', '0 Mbit')


# ---- mesh guard ----
def mesh_guard(adapter):
    fixed = []
    for iface in adapter.mesh_ifaces():
        ok, text = adapter.run(['iw', 'dev', iface, 'get', 'mesh_param', 'mesh_fwding'])
        if ok and re.search(r'\b1\b', text):
            if adapter.run(['iw', 'dev', iface, 'set', 'mesh_param', 'mesh_fwding', '0'])[0]:
                fixed.append(iface)
    return fixed


# ---- traffic shaping (AIMD ceiling on bat0) ----
_ROUTE_TP = re.compile(r'^\s*\*\s+[0-9a-f:]{17}\s+[\d.]+s\s+\(\s*([\d.]+)\)\s+[0-9a-f:]{17}\s+\[\s*([^\]\s]+)\s*\]')


def route_throughput(text):
    """`batctl o -n` -> best selected-route throughput in kbit/s and its interface (BATMAN_V reports Mbit/s)."""
    best = (None, None)
    for line in text.splitlines():
        m = _ROUTE_TP.match(line)
        if m and (best[0] is None or float(m.group(1)) * 1000 > best[0]):
            best = (int(float(m.group(1)) * 1000), m.group(2))
    return best


class Shaper:
    """HTB on bat0: 1:10 = ATAK positions and chat (small, urgent), 1:20 = everything else, each
    with fq_codel so a bulk flow cannot build one long queue in front of the rest. The ceiling sits
    under what batman says the best route carries, so the queue forms here instead of in the radio,
    and moves with the round trip to the neighbors (cut on slow, creep up on fast)."""
    MAX_KBPS = {1: 1200, 2: 2500, 4: 5000, 8: 9500}
    WIFI_MAX = 60000
    HIGH_MS, LOW_MS, STEP_UP, HYST = 150, 40, 400, 150
    ROUTE_SHARE, FLOOR = 0.8, 256
    CLASSES = (('1:10', '0'), ('1:20', '1'))

    def __init__(self, adapter, neighbors):
        self.a, self.neighbors = adapter, neighbors
        self.ceiling, self.applied, self.ready, self.note, self.fq = None, None, False, None, False

    def limits(self):
        width = halow_width(self.a.channel()[1]) if self.a.halow else None
        ok, text = self.a.run(['batctl', 'o', '-n'])
        kbps, iface = route_throughput(text) if ok else (None, None)
        cap = self.MAX_KBPS.get(width, 2500) if (iface is None or iface == self.a.halow) else self.WIFI_MAX
        if kbps is None and any(i != self.a.halow for i in self.a.hardifs()):
            cap = self.WIFI_MAX
        top = min(cap, int(kbps * self.ROUTE_SHARE)) if kbps else cap
        top = max(top, self.FLOOR * 2)
        return top, max(self.FLOOR, top // 10)

    def installed(self):
        ok, text = self.a.run(['tc', 'qdisc', 'show', 'dev', 'bat0'])
        return ok and 'htb 1:' in text

    def stop(self):
        """Off: take the HTB off bat0 (a leftover would keep capping the mesh until a reboot)."""
        if self.ready or self.installed():
            self.a.run(['tc', 'qdisc', 'del', 'dev', 'bat0', 'root'])
        self.ceiling, self.applied, self.ready, self.note = None, None, False, None

    def _class(self, verb, cid, rate, ceil, prio=None):
        cmd = ['tc', 'class', verb, 'dev', 'bat0', 'parent', '1:' if cid == '1:1' else '1:1', 'classid', cid,
               'htb', 'rate', '%dkbit' % rate, 'ceil', '%dkbit' % ceil]
        return cmd + (['prio', prio] if prio is not None else [])   # `change` without prio resets it to 0

    def _leaf(self, cid):
        """fq_codel under a class; a short FIFO if this kernel/tc has no fq_codel. True = fq_codel."""
        base = ['tc', 'qdisc', 'replace', 'dev', 'bat0', 'parent', cid, 'handle', cid[2:] + ':']
        if self.a.run(base + ['fq_codel'])[0]:
            return True
        self.a.run(base + ['pfifo', 'limit', '20'])
        return False

    def setup(self, top):
        share = max(64, top // 5)
        cmds = [['tc', 'qdisc', 'replace', 'dev', 'bat0', 'root', 'handle', '1:', 'htb', 'default', '20'],
                self._class('replace', '1:1', top, top)]
        cmds += [self._class('replace', cid, share, top, prio) for cid, prio in self.CLASSES]
        for port in ('6969', '17012', '4242'):
            cmds.append(['tc', 'filter', 'replace', 'dev', 'bat0', 'parent', '1:', 'protocol', 'ip', 'prio', '1',
                         'u32', 'match', 'ip', 'dport', port, '0xffff', 'flowid', '1:10'])
        self.ready = all(self.a.run(c)[0] for c in cmds)
        self.fq = self.ready and all([self._leaf(cid) for cid, _ in self.CLASSES])
        return self.ready

    def tick(self):
        top, bottom = self.limits()
        if self.ready and not self.installed():   # someone removed the qdisc: build it again
            self.ready, self.applied = False, None
        if not self.ready:
            if not self.setup(top):
                self.note = 'Traffic shaping unavailable (tc/HTB missing on this node?)'
                return
            self.ceiling = top // 4
        rtts = []
        for n in self.neighbors():
            ok, text = self.a.run(['batctl', 'ping', '-c', '1', '-t', '1', n['mac']], timeout=3)
            m = re.search(r'time=(\d+(?:\.\d+)?)', text)
            if ok and m:
                rtts.append(float(m.group(1)))
        peers = self.neighbors()
        if peers and not rtts:
            self.ceiling = self.ceiling * 3 // 5
        elif rtts:
            mid = sorted(rtts)[len(rtts) // 2]
            if mid > self.HIGH_MS:
                self.ceiling = self.ceiling * 3 // 5
            elif mid < self.LOW_MS:
                self.ceiling += self.STEP_UP
        self.ceiling = max(bottom, min(top, self.ceiling))
        if self.applied is None or abs(self.ceiling - self.applied) >= self.HYST:
            self.a.run(self._class('change', '1:1', self.ceiling, self.ceiling))
            for cid, prio in self.CLASSES:
                self.a.run(self._class('change', cid, max(64, self.ceiling // 5), self.ceiling, prio))
            self.applied = self.ceiling
        self.note = 'Mesh ceiling %d kbit/s' % self.ceiling + ('' if self.fq else ' (short queues, no fq_codel)')


# ---- uplink switch (batman gateway server only while this node's own uplink works) ----
def uplink_devices(text, is_mesh):
    """`ip -4 route show default` -> devices of default routes that leave the mesh (eth0, usb0...)."""
    out = []
    for line in text.splitlines():
        m = re.search(r'\bdev (\S+)', line)
        if m and not is_mesh(m.group(1)) and m.group(1) not in out:
            out.append(m.group(1))
    return out


def probe_via(dev, targets=(('1.1.1.1', 443), ('8.8.8.8', 443), ('9.9.9.9', 443), ('1.1.1.1', 53)), timeout=2.0):
    """A TCP connect bound to dev, so the mesh's own default route cannot answer for it."""
    for host, port in targets:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_BINDTODEVICE', 25), dev.encode() + b'\0')
            s.settimeout(timeout)
            s.connect((host, port))
            return True
        except OSError:
            continue
        finally:
            s.close()
    return False


def is_mesh_dev(dev, sys_net=Path('/sys/class/net')):
    return dev.startswith('bat') or (sys_net / dev / 'brif').is_dir() and any(
        b.name.startswith('bat') for b in (sys_net / dev / 'brif').iterdir())


class UplinkSwitch:
    UP_CHECKS, DOWN_CHECKS = 2, 3      # 30 s to start sharing, 45 s to stop

    def __init__(self, runner=run, probe=probe_via, is_mesh=is_mesh_dev):
        self.run, self.probe, self.is_mesh = runner, probe, is_mesh
        self.good = self.bad = 0
        self.note = None

    def mode(self):
        ok, text = self.run(['batctl', 'gw_mode'])
        word = text.strip().split()[0] if ok and text.strip() else ''
        return word if word in ('server', 'client', 'off') else None

    def tick(self):
        ok, text = self.run(['ip', '-4', 'route', 'show', 'default'])
        devs = uplink_devices(text, self.is_mesh) if ok else []
        live = [d for d in devs if self.probe(d)]
        if live:
            self.good, self.bad = self.good + 1, 0
        else:
            self.good, self.bad = 0, self.bad + 1
        mode = self.mode()
        if mode is None:
            self.note = 'Uplink switch: batman gateway mode unreadable'
            return
        want = mode
        if self.good >= self.UP_CHECKS:
            want = 'server'
        elif self.bad >= self.DOWN_CHECKS:
            want = 'client'
        if want != mode:
            self.run(['batctl', 'gw_mode', want])
            print('Recovery: uplink %s, batman gateway %s -> %s' % (', '.join(live) or 'down', mode, want), flush=True)
            mode = want
        self.note = ('Sharing internet from ' + ', '.join(live)) if mode == 'server' and live else (
            'Using another node\'s internet' if mode == 'client' else 'Gateway ' + mode)


# ---- service ----
def setting(name, state=STATE):
    try:
        return int((Path(state) / ('recovery-' + name)).read_text().strip()) == 1
    except (OSError, ValueError):
        return DEFAULTS[name] == 1


def main():
    from . import radios
    from .core import Node, run as core_run
    node = Node()
    a = Adapter(node.halow_iface())
    log = RebootLog()
    print('Recovery: previous shutdown: %s' % (log.classify() or 'n/a'), flush=True)

    def live():
        return [n for n in radios.neighbors(core_run, a.halow).get('neighbors', []) if n.get('mac')]

    def reboot():
        subprocess.run(['sync'], timeout=30, check=False)
        subprocess.run(['reboot'], timeout=30, check=False)

    def halow_peers():
        return [n for n in live() if n.get('interface') == a.halow]

    watchdog, latch = RadioWatchdog(a, reboot), McsLatch(a)
    peerdog = PeerWatchdog(a, halow_peers, reboot)
    links = LinkCheck(a, lambda: setting('link-kick'))
    demote, shaper, uplink = LinkDemote(a), Shaper(a, live), UplinkSwitch()
    status, last = {}, {}

    def every(name, seconds):
        now = time.monotonic()
        if now - last.get(name, -1e9) >= seconds:
            last[name] = now
            return True
        return False

    while True:
        try:
            if every('heartbeat', 60):
                log.heartbeat()
            if every('mesh-join', 30):
                from . import mesh_join
                if mesh_join.tick(reboot=reboot):
                    print('Recovery: temporary mesh join ran out; old mesh settings restored, rebooting', flush=True)
            if setting('radio-watchdog'):
                watchdog.tick()
                status['radio_watchdog'] = watchdog.note
            if setting('peer-watchdog'):
                peerdog.tick()
                status['peer_watchdog'] = peerdog.note
            if setting('mcs-latch'):
                latch.tick()
                status['mcs_latch'] = latch.note
            if setting('link-check') and every('links', 10):
                status['links'] = links.tick()
            if setting('link-demote') and every('demote', 2):
                status['demoted'] = demote.tick()
            if setting('mesh-guard') and every('guard', 600):
                fixed = mesh_guard(a)
                status['mesh_guard'] = ('Set mesh forwarding off on ' + ', '.join(fixed)) if fixed else 'Mesh forwarding off'
            if setting('qos'):
                if every('qos', 3):
                    shaper.tick()
                    status['qos'] = shaper.note
            elif every('qos-off', 30):
                shaper.stop()
                status.pop('qos', None)
            if setting('uplink-switch') and every('uplink', 15):
                uplink.tick()
                status['uplink'] = uplink.note
            if every('status', 10):
                status['reboots'] = log.recent()
                status['settings'] = {k: setting(k) for k in DEFAULTS}
                tmp = STATUS_FILE.with_suffix('.tmp')
                tmp.write_text(json.dumps(status))
                os.replace(tmp, STATUS_FILE)
        except Exception as e:
            print('Recovery: %s' % e, flush=True)
        time.sleep(1)


if __name__ == '__main__':
    main()
