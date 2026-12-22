"""Post-process the demo recording: cuts, status-bar crop, notification-card zoom,
caption band, tap highlights, loudness. Usage: python3 post.py <dir with raw.mp4 + timeline.json> <out.mp4>"""
import json, os, subprocess, sys
from PIL import Image, ImageDraw, ImageFont

D, OUT = sys.argv[1], sys.argv[2]
W, H = 1080, 2424
STATUS = 140            # status bar cropped off (notification icons, wifi name)
BAND = 300              # caption band on top
APP_H = H - STATUS
OUT_H = BAND + APP_H
FPS = 60
BG = (11, 14, 20)
ACCENT = (43, 212, 163)
tl = json.load(open(os.path.join(D, 'timeline.json')))
work = os.path.join(D, 'post'); os.makedirs(work, exist_ok=True)

def dur(path):
    return float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path]).decode().strip())

raw = os.path.join(D, 'raw.mp4')
total = dur(raw)

# ---- timeline: kept intervals (source seconds) and their mode ----------------
cuts = sorted([(a / 1000, b / 1000) for a, b in tl.get('cuts', []) if b > a])
# optional keep window "start:end" (source seconds): everything outside it is cut
if len(sys.argv) > 3:
    ka, kb = [float(x) for x in sys.argv[3].split(':')]
    kb = min(kb, total)
    cuts = sorted(cuts + [(0.0, ka)] * (ka > 0) + [(kb, total)] * (kb < total))
c0, c1 = [x / 1000 for x in tl['segC']]
bounds = sorted({0.0, total, c0, c1, *[x for ab in cuts for x in ab]})
pieces = []
for a, b in zip(bounds, bounds[1:]):
    if b - a < 0.05:
        continue
    mid = (a + b) / 2
    if any(x <= mid < y for x, y in cuts):
        continue
    pieces.append((a, b, 'card' if c0 <= mid < c1 else 'app'))

def to_out(t):
    """source second -> output second (None if cut)."""
    acc = 0.0
    for a, b, _ in pieces:
        if a <= t < b:
            return acc + (t - a)
        acc += b - a
    return None

out_total = sum(b - a for a, b, _ in pieces)

# ---- caption images ----------------------------------------------------------
fb = '/System/Library/Fonts/Supplemental/Arial Bold.ttf'
fr = '/System/Library/Fonts/Supplemental/Arial.ttf'
logo = Image.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'backend', 'app', 'web', 'icon-1024.png')).convert('RGBA').resize((150, 150))

def wrap(draw, text, font, width):
    words, lines, cur = text.split(), [], ''
    for w in words:
        t = (cur + ' ' + w).strip()
        if draw.textlength(t, font=font) <= width:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines

def caption_png(i, title, sub):
    im = Image.new('RGBA', (W, BAND), BG + (255,))
    d = ImageDraw.Draw(im)
    im.alpha_composite(logo, (40, (BAND - 150) // 2))
    x, maxw = 220, W - 220 - 40
    tf = ImageFont.truetype(fb, 56)
    sf = ImageFont.truetype(fr, 36)
    tl_ = wrap(d, title, tf, maxw)[:2]
    sl = wrap(d, sub, sf, maxw)[:3]
    h = len(tl_) * 64 + (10 if sl else 0) + len(sl) * 44
    y = (BAND - h) // 2
    for ln in tl_:
        d.text((x, y), ln, font=tf, fill=(255, 255, 255)); y += 64
    y += 10
    for ln in sl:
        d.text((x, y), ln, font=sf, fill=(180, 190, 205)); y += 44
    d.rectangle([0, BAND - 6, W, BAND], fill=ACCENT + (255,))
    p = os.path.join(work, f'cap{i:02d}.png'); im.save(p); return p

caps = []
cues = tl['cues']
for i, c in enumerate(cues):
    s = to_out(c['t'] / 1000)
    if s is None:   # cue inside a cut: show from the end of that cut
        s = next((to_out(b) for a, b in cuts if a <= c['t'] / 1000 < b and to_out(b) is not None), None)
    if s is None:
        continue
    caps.append([s, caption_png(i, c['text'], c.get('sub', ''))])
caps.sort()
for k in range(len(caps)):
    caps[k].append(caps[k + 1][0] if k + 1 < len(caps) else out_total)

# ---- tap ring ---------------------------------------------------------------
R = 80
ring = Image.new('RGBA', (2 * R, 2 * R), (0, 0, 0, 0))
dr = ImageDraw.Draw(ring)
dr.ellipse([6, 6, 2 * R - 6, 2 * R - 6], fill=ACCENT + (70,), outline=ACCENT + (255,), width=10)
ring_p = os.path.join(work, 'ring.png'); ring.save(ring_p)
marks = []   # (start, end, x, y) in output time / output pixels
for tp in tl['taps']:
    t = to_out(tp['t'] / 1000)
    if t is None or tp['kind'] == 'key':
        continue
    src = tp['t'] / 1000
    if c0 <= src < c1:      # during the card zoom the coordinates don't apply
        continue
    y = tp['y'] - STATUS + BAND
    if y < BAND:
        continue
    if tp['kind'] == 'tap':
        marks.append((t, t + 0.45, tp['x'], y))
    else:   # swipe / long-press: ring at the start, and at the end of a drag
        ln = tp.get('ms', 600) / 1000
        marks.append((t, t + min(ln, 1.3), tp['x'], y))
        if (tp['x2'], tp['y2']) != (tp['x'], tp['y']):
            marks.append((t + ln * 0.7, t + ln + 0.2, tp['x2'], tp['y2'] - STATUS + BAND))

# ---- ffmpeg graph ------------------------------------------------------------
card = tl.get('cardBox') or {'y1': 1320, 'y2': 1780}
cy1, cy2 = card['y1'], card['y2']
fc = [f'[0:v]fps={FPS},setpts=PTS-STARTPTS,format=yuv420p[vf]', '[0:a]aresample=48000,asetpts=PTS-STARTPTS[af]']
n = len(pieces)
fc.append(f'[vf]split={n}' + ''.join(f'[vs{i}]' for i in range(n)))
fc.append(f'[af]asplit={n}' + ''.join(f'[as{i}]' for i in range(n)))
for i, (a, b, mode) in enumerate(pieces):
    tr = f'trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS'
    if mode == 'app':
        fc.append(f'[vs{i}]{tr},crop={W}:{APP_H}:0:{STATUS},pad={W}:{OUT_H}:0:{BAND}:color=0x0b0e14[v{i}]')
    else:   # notification shade: only the media card, zoomed, on the dark canvas
        ch = cy2 - cy1
        sc = 1.0 if ch * 1.0 > APP_H else 1.0
        fc.append(f'[vs{i}]{tr},crop={W}:{ch}:0:{cy1},scale={W}:-2,pad={W}:{OUT_H}:0:(oh-ih)/2+{BAND // 2}:color=0x0b0e14[v{i}]')
    fc.append(f'[as{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}]')
fc.append(''.join(f'[v{i}][a{i}]' for i in range(n)) + f'concat=n={n}:v=1:a=1[vc][ac]')
inputs = ['-i', raw]
last = 'vc'
k = 1
for s, p, e in caps:
    inputs += ['-loop', '1', '-i', p]
    fc.append(f'[{last}][{k}:v]overlay=0:0:enable=\'between(t,{s:.3f},{e:.3f})\':shortest=1[c{k}]'); last = f'c{k}'; k += 1
inputs += ['-loop', '1', '-i', ring_p]
ring_idx = k
fc.append(f'[{ring_idx}:v]format=rgba,split={max(1, len(marks))}' + ''.join(f'[r{j}]' for j in range(max(1, len(marks)))))
for j, (s, e, x, y) in enumerate(marks):
    fc.append(f'[{last}][r{j}]overlay={x - R}:{y - R}:enable=\'between(t,{s:.3f},{e:.3f})\':shortest=1[m{j}]'); last = f'm{j}'
if not marks:
    fc.append('[r0]nullsink')
fc.append(f'[{last}]format=yuv420p[vout]')
fc.append('[ac]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]')
graph = os.path.join(work, 'graph.txt'); open(graph, 'w').write(';\n'.join(fc))
cmd = ['ffmpeg', '-v', 'error', '-stats', '-y', *inputs, '-/filter_complex', graph, '-map', '[vout]', '-map', '[aout]',
       '-t', f'{out_total:.3f}', '-c:v', 'libx264', '-preset', 'slow', '-crf', '18', '-profile:v', 'high', '-pix_fmt', 'yuv420p',
       '-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart', OUT]
print('pieces', len(pieces), 'captions', len(caps), 'taps', len(marks), 'out duration %.1fs' % out_total)
subprocess.run(cmd, check=True)
small = None
if len(sys.argv) > 4 and sys.argv[4] == 'small':
    small = OUT.replace('.mp4', '-720p.mp4')
if small: subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', OUT, '-vf', 'scale=720:-2', '-c:v', 'libx264', '-preset', 'slow', '-crf', '24',
                '-c:a', 'aac', '-b:a', '160k', '-movflags', '+faststart', small], check=True)
print('wrote', OUT)
