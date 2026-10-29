"""Radio Overview: what the radios see, as observed numbers with their age.

Read-only. Everything comes from tools OpenMANET already ships: batctl (neighbors,
originators, translation and ARP tables), `iw station dump` on each mesh and access-point
interface, `iw survey dump` for airtime where the driver reports it, dnsmasq's lease file
and gpsd. Nothing here scans channels or changes a radio setting.

Honest numbers: traffic is what the byte counters showed between two samples (observed,
not link capacity); batman throughput is batman's own estimate; a value the driver does
not report is None, never a guess.
"""
import json
import re
import socket
import threading
import time
import urllib.request
from pathlib import Path

from . import radios

_MAC = re.compile(r'\b([0-9a-f]{2}(?::[0-9a-f]{2}){5})\b', re.I)
_IPV4 = re.compile(r'\b(\d{1,3}(?:\.\d{1,3}){3})\b')
_SEEN = re.compile(r'\b([\d.]+)s\b')
_SPEED = re.compile(r'\(\s*([\d.]+)\s*\)')
_DBM = re.compile(r'(-?\d+)(?:\s*\[[^\]]*\])?\s*dBm')

# Signal colours shared with the web page: green >= -65, amber -65 to -78, red below.
GOOD_DBM, FAIR_DBM = -65, -78


def signal_grade(dbm):
    if dbm is None:
        return None
    return 'good' if dbm >= GOOD_DBM else 'fair' if dbm >= FAIR_DBM else 'poor'


def _out(run, argv):
    r = run(argv)
    return r.get('output', '') if r.get('ok') else None


# ---- parsers (pure, tested with captured output) ----

def parse_station_dump(text):
    """`iw dev X station dump` -> {mac: {...}}. Fields the driver leaves out stay None."""
    out, cur = {}, None
    for raw in (text or '').splitlines():
        line = raw.strip()
        if line.startswith('Station '):
            m = _MAC.search(line)
            cur = None
            if m:
                cur = out.setdefault(m.group(1).lower(), {
                    'signal_dbm': None, 'signal_avg_dbm': None, 'inactive_ms': None,
                    'rx_bytes': None, 'tx_bytes': None, 'tx_bitrate_mbps': None,
                    'rx_bitrate_mbps': None, 'tx_retries': None, 'tx_failed': None,
                    'plink': None, 'connected_s': None})
            continue
        if cur is None or ':' not in line:
            continue
        key, _, val = line.partition(':')
        key, val = key.strip().lower(), val.strip()
        num = re.match(r'-?\d+(?:\.\d+)?', val)
        if key == 'signal':
            m = _DBM.search(val)
            cur['signal_dbm'] = int(m.group(1)) if m else None
        elif key == 'signal avg':
            m = _DBM.search(val)
            cur['signal_avg_dbm'] = int(m.group(1)) if m else None
        elif key == 'inactive time' and num:
            cur['inactive_ms'] = int(float(num.group(0)))
        elif key in ('rx bytes', 'tx bytes', 'tx retries', 'tx failed') and num:
            cur[key.replace(' ', '_')] = int(num.group(0))
        elif key in ('tx bitrate', 'rx bitrate') and num:
            cur[key.replace(' ', '_') + '_mbps'] = float(num.group(0))
        elif key == 'mesh plink':
            cur['plink'] = val.split()[0] if val else None
        elif key == 'connected time' and num:
            cur['connected_s'] = int(float(num.group(0)))
    return out


def parse_survey(text):
    """The [in use] channel from `iw dev X survey dump`: active and busy time in ms."""
    block, blocks = None, []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if line.startswith('Survey data') or line.startswith('frequency:'):
            if line.startswith('frequency:'):
                block = {'in_use': '[in use]' in line}
                blocks.append(block)
            continue
        if block is None or ':' not in line:
            continue
        key, _, val = line.partition(':')
        num = re.match(r'\d+', val.strip())
        if num and key.strip() in ('channel active time', 'channel busy time'):
            block[key.strip().split()[1]] = int(num.group(0))
    use = next((b for b in blocks if b.get('in_use')), None)
    if not use or 'active' not in use or 'busy' not in use:
        return None
    return {'active_ms': use['active'], 'busy_ms': use['busy']}


def parse_originators(text):
    """`batctl o -n` -> [{originator, nexthop, interface, last_seen_s, throughput_mbps, best}]."""
    out = []
    for line in (text or '').splitlines():
        if line.lstrip().startswith('[') or 'Originator' in line:
            continue
        macs = _MAC.findall(line)
        seen = _SEEN.search(line)
        if len(macs) < 2 or not seen:
            continue
        speed = _SPEED.search(line)
        iface = re.search(r'\[\s*([^\]\s]+)\s*\]', line)
        out.append({'originator': macs[0].lower(), 'nexthop': macs[1].lower(),
                    'interface': iface.group(1) if iface else None,
                    'last_seen_s': float(seen.group(1)),
                    'throughput_mbps': float(speed.group(1)) if speed else None,
                    'best': line.lstrip().startswith('*')})
    return out


def parse_translation(text):
    """`batctl tg -n`: client MAC -> the originator that announced it."""
    out = {}
    for line in (text or '').splitlines():
        if line.lstrip().startswith('['):
            continue
        macs = _MAC.findall(line)
        if len(macs) >= 2:
            out.setdefault(macs[0].lower(), macs[-1].lower())
    return out


def parse_dat(text):
    """`batctl dc -n`: client MAC -> IPv4."""
    out = {}
    for line in (text or '').splitlines():
        if line.lstrip().startswith('['):
            continue
        ip, mac = _IPV4.search(line), _MAC.search(line)
        if ip and mac:
            out.setdefault(mac.group(1).lower(), ip.group(1))
    return out


def parse_leases(text):
    """dnsmasq /tmp/dhcp.leases: mac -> {ip, name}."""
    out = {}
    for line in (text or '').splitlines():
        parts = line.split()
        if len(parts) >= 4 and _MAC.fullmatch(parts[1]):
            out[parts[1].lower()] = {'ip': parts[2], 'name': None if parts[3] == '*' else parts[3]}
    return out


def parse_bat_hosts(text):
    out = {}
    for line in (text or '').splitlines():
        parts = line.split()
        if len(parts) >= 2 and _MAC.fullmatch(parts[0]):
            out[parts[0].lower()] = parts[1]
    return out


# ---- live state between samples (traffic and airtime are deltas) ----

class Deltas:
    """Byte and airtime counters from the previous sample, so a reading is a rate."""
    def __init__(self, clock=time.monotonic):
        self.clock, self.prev, self.lock = clock, {}, threading.Lock()

    def rate(self, key, rx, tx):
        """kbit/s observed since the last sample for this key, or None on the first."""
        now = self.clock()
        with self.lock:
            last = self.prev.get(key)
            self.prev[key] = (now, rx, tx)
        if not last or rx is None or tx is None or last[1] is None or last[2] is None:
            return None
        dt = now - last[0]
        if dt < 1 or rx < last[1] or tx < last[2]:   # counters reset (link re-formed)
            return None
        return {'rx_kbps': round((rx - last[1]) * 8 / dt / 1000, 1),
                'tx_kbps': round((tx - last[2]) * 8 / dt / 1000, 1), 'over_s': round(dt)}

    def airtime(self, key, survey):
        if not survey:
            return None
        now = self.clock()
        with self.lock:
            last = self.prev.get(key)
            self.prev[key] = (now, survey['active_ms'], survey['busy_ms'])
        if not last:
            return None
        active, busy = survey['active_ms'] - last[1], survey['busy_ms'] - last[2]
        if active <= 0 or busy < 0:
            return None
        return {'percent': round(min(100.0, 100.0 * busy / active), 1), 'over_s': round(now - last[0])}


class Names:
    """Node names for mesh IPs from each node's public /api/field/hello, cached."""
    TTL = 120

    def __init__(self, fetch=None, clock=time.time):
        self.fetch = fetch or self._fetch
        self.clock, self.cache, self.lock = clock, {}, threading.Lock()

    @staticmethod
    def _fetch(ip):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://%s:8787/api/field/hello' % ip, timeout=1.2) as r:
            return json.loads(r.read(65536))

    def get(self, ips):
        out, todo = {}, []
        now = self.clock()
        with self.lock:
            for ip in ips:
                hit = self.cache.get(ip)
                if hit and now - hit[0] < self.TTL:
                    out[ip] = hit[1]
                else:
                    todo.append(ip)

        def one(ip):
            try:
                h = self.fetch(ip)
                v = {'name': h.get('callsign') or h.get('node'), 'node': h.get('node'),
                     'version': h.get('version')}
            except Exception:
                v = None
            with self.lock:
                self.cache[ip] = (self.clock(), v)
            out[ip] = v
        threads = [threading.Thread(target=one, args=(ip,), daemon=True) for ip in todo[:16]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(2)
        return out


# ---- the overview ----

def _ap_interfaces(iw_text, halow_iface):
    from . import network
    return [w['name'] for w in network.wireless(iw_text, halow_iface)
            if w['type'] == 'AP' and not w['halow']]


def build(run, halow_iface, deltas, names=None, root=Path('/'), self_ip=None, clock=time.time):
    """Topology, neighbor and path tables, phones and airtime for this node."""
    f = lambda p: Path(root) / p.lstrip('/')
    read = lambda p: (f(p).read_text(errors='replace') if f(p).is_file() else '')
    now = clock()

    mesh_ifs = radios.mesh_interfaces(run, halow_iface, sysfs=str(f('/sys/class/net')))
    own_macs = {i['mac'] for i in mesh_ifs if i.get('mac')}
    neigh = radios.neighbors(run, halow_iface)
    origs = parse_originators(_out(run, ['batctl', 'o', '-n']))
    tg = parse_translation(_out(run, ['batctl', 'tg', '-n']))
    dat = parse_dat(_out(run, ['batctl', 'dc', '-n']))
    hosts = parse_bat_hosts(read('/etc/bat-hosts'))

    # Station dumps on every mesh interface: signal and byte counters per neighbor radio.
    stations = {}
    for i in mesh_ifs:
        for mac, st in parse_station_dump(_out(run, ['iw', 'dev', i['interface'], 'station', 'dump'])).items():
            stations[(i['interface'], mac)] = st

    # Which originator (node) owns each neighbor radio MAC. A node's originator MAC is one
    # of its radios; its other radio is matched to it by the strongest route through it.
    live_origs = [o for o in origs if o['last_seen_s'] <= radios.FRESH_S and o['originator'] not in own_macs]
    orig_set = {o['originator'] for o in live_origs}
    owner = {}
    for n in neigh.get('neighbors', []):
        mac = n['mac']
        if mac in orig_set:
            owner[mac] = mac
    for n in neigh.get('neighbors', []):
        mac = n['mac']
        if mac in owner:
            continue
        via = [o for o in live_origs if o['nexthop'] == mac]
        direct = [o for o in via if o['originator'] in owner.values()] or via
        if direct:
            owner[mac] = max(direct, key=lambda o: o['throughput_mbps'] or 0)['originator']
        else:
            owner[mac] = mac

    # Node IPs: originator -> announced clients (tg) -> their IP (dat).
    ip_of = {}
    for client, orig in tg.items():
        if client in dat and orig not in ip_of:
            ip_of[orig] = dat[client]
    for mac, ip in dat.items():       # a node's own bat0/bridge MAC can be in DAT directly
        if mac in orig_set and mac not in ip_of:
            ip_of[mac] = ip
    ips = sorted({ip for ip in ip_of.values() if ip and ip != self_ip})
    hello = names.get(ips) if names else {}

    def label(orig):
        ip = ip_of.get(orig)
        h = hello.get(ip) if ip else None
        return (h or {}).get('name') or hosts.get(orig) or ip or orig

    # Neighbor table: one row per radio link.
    links = []
    for n in neigh.get('neighbors', []):
        st = stations.get((n['interface'], n['mac'])) or {}
        sig = st.get('signal_avg_dbm') if st.get('signal_avg_dbm') is not None else st.get('signal_dbm')
        traffic = deltas.rate(('link', n['interface'], n['mac']), st.get('rx_bytes'), st.get('tx_bytes'))
        o = owner.get(n['mac'], n['mac'])
        links.append({
            'node': o, 'name': label(o), 'mac': n['mac'], 'interface': n['interface'],
            'transport': n['transport'], 'signal_dbm': st.get('signal_dbm'),
            'signal_avg_dbm': st.get('signal_avg_dbm'), 'grade': signal_grade(sig),
            'throughput_mbps': n.get('throughput_mbps'),
            'tx_bitrate_mbps': st.get('tx_bitrate_mbps'), 'rx_bitrate_mbps': st.get('rx_bitrate_mbps'),
            'last_heard_s': (st['inactive_ms'] / 1000) if st.get('inactive_ms') is not None else n['last_seen_s'],
            'state': st.get('plink') or ('ESTAB' if n['last_seen_s'] <= radios.FRESH_S else 'STALE'),
            'tx_retries': st.get('tx_retries'), 'tx_failed': st.get('tx_failed'),
            'traffic': traffic})

    # Nodes: direct peers (any live link) and multi-hop ones (best route via another node).
    direct_ids = {l['node'] for l in links}
    best = {}
    for o in live_origs:
        cur = best.get(o['originator'])
        if o['best'] or cur is None:
            if cur is None or (o['best'] and not cur['best']):
                best[o['originator']] = o
    nodes, paths = [], []
    for orig in sorted(direct_ids | set(best)):
        my_links = [l for l in links if l['node'] == orig]
        b = best.get(orig)
        entry = {'id': orig, 'name': label(orig), 'ip': ip_of.get(orig),
                 'version': ((hello.get(ip_of.get(orig)) or {}).get('version') if ip_of.get(orig) else None),
                 'direct': bool(my_links), 'links': [l['mac'] + '@' + l['interface'] for l in my_links]}
        if my_links:
            strongest = max(my_links, key=lambda l: (l['signal_avg_dbm'] if l['signal_avg_dbm'] is not None
                                                     else l['signal_dbm'] if l['signal_dbm'] is not None else -999))
            sig = strongest['signal_avg_dbm'] if strongest['signal_avg_dbm'] is not None else strongest['signal_dbm']
            used = next((l for l in my_links if b and l['mac'] == b['nexthop']), strongest)
            entry.update({'signal_dbm': sig, 'grade': signal_grade(sig), 'best_transport': used['transport']})
        elif b:
            via = owner.get(b['nexthop'], b['nexthop'])
            entry.update({'via': via, 'via_name': label(via), 'throughput_mbps': b['throughput_mbps'],
                          'last_seen_s': b['last_seen_s'], 'interface': b['interface']})
            paths.append({'node': orig, 'name': label(orig), 'via': via, 'via_name': label(via),
                          'interface': b['interface'],
                          'transport': 'HaLow' if b['interface'] == halow_iface else 'Wi-Fi',
                          'throughput_mbps': b['throughput_mbps'], 'last_seen_s': b['last_seen_s']})
        nodes.append(entry)

    # Phones on this node's access point(s).
    iw_text = _out(run, ['iw', 'dev']) or ''
    leases = parse_leases(read('/tmp/dhcp.leases'))
    phones = []
    for ap in _ap_interfaces(iw_text, halow_iface):
        for mac, st in parse_station_dump(_out(run, ['iw', 'dev', ap, 'station', 'dump'])).items():
            lease = leases.get(mac) or {}
            sig = st.get('signal_avg_dbm') if st.get('signal_avg_dbm') is not None else st.get('signal_dbm')
            phones.append({'mac': mac, 'name': lease.get('name'), 'ip': lease.get('ip'), 'interface': ap,
                           'signal_dbm': sig, 'grade': signal_grade(sig),
                           'last_heard_s': (st['inactive_ms'] / 1000) if st.get('inactive_ms') is not None else None,
                           'connected_s': st.get('connected_s'),
                           'tx_bitrate_mbps': st.get('tx_bitrate_mbps'),
                           'traffic': deltas.rate(('phone', ap, mac), st.get('rx_bytes'), st.get('tx_bytes'))})

    # Airtime on the HaLow channel, from survey counters if the driver keeps them.
    airtime = None
    if halow_iface:
        airtime = deltas.airtime(('air', halow_iface), parse_survey(_out(run, ['iw', 'dev', halow_iface, 'survey', 'dump'])))

    return {
        'generated': int(now),
        'interfaces': mesh_ifs,
        'nodes': nodes, 'links': links, 'paths': paths, 'phones': phones,
        'airtime': airtime,
        'counts': {'peers': len(nodes), 'direct': len(direct_ids), 'links_up': len(links),
                   'links_weak': sum(1 for l in links if l['grade'] == 'poor'),
                   'phones': len(phones)},
        'notes': {'traffic': 'Observed on the link since the last sample, not link capacity.',
                  'throughput': 'batman-adv\'s own estimate of the link.',
                  'signal': 'Average signal from the radio driver; green >= %d dBm, amber to %d, red below.' % (GOOD_DBM, FAIR_DBM)},
    }


def _iso_utc(text):
    """gpsd's '2026-11-05T05:00:00.000Z' to epoch seconds (datetime is not on the node)."""
    m = re.match(r'(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d(?:\.\d+)?)Z?$', str(text))
    if not m:
        return None
    y, mo, d, h, mi = (int(x) for x in m.groups()[:5])
    y2 = y - (mo <= 2)                       # days from civil (H. Hinnant)
    era = y2 // 400
    yoe = y2 - era * 400
    doy = (153 * (mo + (-3 if mo > 2 else 9)) + 2) // 5 + d - 1
    days = era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + doy - 719468
    return days * 86400 + h * 3600 + mi * 60 + float(m.group(6))


def gps_detail(host='127.0.0.1', port=2947, timeout=2.0, connect=socket.create_connection, clock=time.time):
    """gpsd TPV plus SKY: fix, speed, heading, satellites, accuracy and fix age."""
    try:
        with connect((host, port), timeout=timeout) as s:
            s.sendall(b'?WATCH={"enable":true,"json":true};\n')
            buf, tpv, sky, devices = b'', None, None, None
            deadline = clock() + timeout
            while len(buf) < 131072 and clock() < deadline and not (tpv and sky):
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
                lines = buf.split(b'\n')
                buf = lines[-1]
                for line in lines[:-1]:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    c = msg.get('class')
                    if c == 'DEVICES':
                        devices = msg.get('devices', [])
                    elif c == 'TPV' and msg.get('mode') is not None:
                        tpv = msg
                    elif c == 'SKY' and ('satellites' in msg or 'uSat' in msg):
                        sky = msg
                # No device: gpsd sends DEVICES then nothing more.
                if devices == [] and tpv is None:
                    break
    except OSError:
        return {'available': False, 'state': 'GPS ABSENT', 'message': 'GPS service not running'}
    if devices == [] and tpv is None:
        return {'available': True, 'state': 'GPS ABSENT', 'message': 'No GPS device attached'}
    tpv = tpv or {}
    sats = (sky or {}).get('satellites') or []
    used = (sky or {}).get('uSat', sum(1 for x in sats if x.get('used')) if sats else None)
    seen = (sky or {}).get('nSat', len(sats) if sats else None)
    age = None
    if tpv.get('time'):
        t = _iso_utc(tpv['time'])
        age = None if t is None else max(0, round(clock() - t))
    mode = tpv.get('mode', 0)
    out = {'available': True, 'state': 'FIX' if mode >= 2 else 'NO FIX', 'mode': mode,
           'sats_used': used, 'sats_seen': seen, 'fix_age_s': age,
           'hdop': (sky or {}).get('hdop')}
    if mode >= 2:
        out.update({'lat': tpv.get('lat'), 'lon': tpv.get('lon'),
                    'alt': tpv.get('altMSL', tpv.get('alt')), 'speed_mps': tpv.get('speed'),
                    'track_deg': tpv.get('track'), 'eph_m': tpv.get('eph'), 'epv_m': tpv.get('epv')})
    return out
