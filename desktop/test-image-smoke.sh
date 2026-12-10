#!/bin/bash
# Smoke test of the built desktop image: start the desktop the way a room does (exec desktop-up),
# then check input, screenshot and the web port. Usage: test-image-smoke.sh IMAGE SERVER [RUNTIME]
#   SERVER   x11vnc | tigervnc | kasm      RUNTIME  runc (default) | runsc (gVisor, what sealed rooms run under)
# The image CMD (supervised start, desktop-up --tunnel --foreground) is overridden with sleep infinity,
# as the sealed service does today; desktop/test-image.sh covers the CMD. No network: nothing is fetched
# at start and no tunnel is made.
set -u
IMAGE="${1:?image}"; SERVER="${2:?tigervnc, x11vnc or kasm}"; RUNTIME="${3:-runc}"
fail=0
ok()  { echo "ok   $*"; }
bad() { echo "FAIL $*"; fail=1; }
cid="$(docker run -d --runtime "$RUNTIME" --network none "$IMAGE" sleep infinity)" || { echo "FAIL container did not start under $RUNTIME"; exit 1; }
trap 'docker rm -f "$cid" >/dev/null 2>&1' EXIT
x() { docker exec "$cid" "$@"; }
t0=$(date +%s.%N)
if x desktop-up --server "$SERVER" --room smoke; then ok "desktop-up --server $SERVER"; else bad "desktop-up --server $SERVER exited non-zero"; fi
t1=$(date +%s.%N)
echo "info desktop-up took $(echo "$t1 - $t0" | bc) s under $RUNTIME"
x env DISPLAY=:1 xdpyinfo >/dev/null 2>&1 && ok "display :1 answers" || bad "display :1 does not answer"
[ "$(x cat /run/desktop/state 2>/dev/null)" = ready ] && ok "state ready" || bad "state is not ready"
x env DISPLAY=:1 xdotool mousemove 123 234 >/dev/null 2>&1
loc="$(x env DISPLAY=:1 xdotool getmouselocation 2>/dev/null)"
case "$loc" in *"x:123 y:234"*) ok "xdotool moves the pointer" ;; *) bad "pointer not at 123,234: $loc" ;; esac
x shot --b64 2>/dev/null | tr -d '\n' | base64 -d > /tmp/smoke-shot.png 2>/dev/null
size=$(stat -c %s /tmp/smoke-shot.png 2>/dev/null || echo 0)
magic="$(head -c 8 /tmp/smoke-shot.png | od -An -tx1 | tr -d ' \n')"
if [ "$magic" = 89504e470d0a1a0a ] && [ "$size" -gt 500 ]; then ok "screenshot is a PNG of $size bytes"; else bad "screenshot magic=$magic size=$size"; fi
pw="$(x cat /work/vnc-password 2>/dev/null)"
[ ${#pw} -eq 12 ] && ok "room password generated" || bad "room password missing"
code() { x curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" 2>/dev/null; }
if [ "$SERVER" = kasm ]; then
  c="$(code http://127.0.0.1:6080/)";                      [ "$c" = 401 ] && ok "web port refuses without the password (401)" || bad "web port without password answered $c, want 401"
  c="$(code -u "cathedral:wrong-$pw" http://127.0.0.1:6080/)"; [ "$c" = 401 ] && ok "web port refuses a wrong password (401)" || bad "web port with a wrong password answered $c, want 401"
  c="$(code -u "cathedral:$pw" http://127.0.0.1:6080/)";   [ "$c" = 200 ] && ok "web port serves the client with the password (200)" || bad "web port with the password answered $c, want 200"
  x pgrep -x x11vnc >/dev/null 2>&1 && bad "x11vnc is running in kasm mode" || ok "no x11vnc in kasm mode"
  x pgrep -x Xvfb   >/dev/null 2>&1 && bad "Xvfb is running in kasm mode"   || ok "no Xvfb in kasm mode"
else
  c="$(code http://127.0.0.1:6080/)"; [ "$c" = 200 ] && ok "web port serves the viewer page (200)" || bad "web port answered $c, want 200"
  # The VNC server behind the page: it must ask for the password (security type 2) and never offer "none" (1).
  rfb="$(x python3 -c '
import socket
s = socket.create_connection(("127.0.0.1", 5901), timeout=5)
banner = s.recv(12); s.sendall(banner)
n = s.recv(1)[0]; types = list(s.recv(n)) if n else []
print(banner.decode().strip(), "types", sorted(types))' 2>&1 | tail -1)"
  case "$rfb" in "RFB 003.008 types [2]") ok "VNC on 5901 offers password auth only ($rfb)" ;; *) bad "VNC on 5901 said: $rfb (want RFB 003.008 types [2])" ;; esac
  if [ "$SERVER" = tigervnc ]; then
    x pgrep -x x11vnc >/dev/null 2>&1 && bad "x11vnc is running in tigervnc mode" || ok "no x11vnc in tigervnc mode"
    x pgrep -x Xvfb   >/dev/null 2>&1 && bad "Xvfb is running in tigervnc mode"   || ok "no Xvfb in tigervnc mode"
    x pgrep -x Xtigervnc >/dev/null 2>&1 && ok "Xtigervnc is the display" || bad "Xtigervnc is not running"
  fi
fi
# Wallpaper choice (--wallpaper). bg prints "<unique colours> <colour>" for a 900x450 region of bare desktop
# (below the panel, away from the pointer). A solid background is exactly "1 RRGGBB". The first check is
# the control: the branded wallpaper must read as many colours there, or the probe proves nothing. (The
# first version of this test read one pixel that is the same dark colour in the branded picture, so it
# passed "neutral" while the branded picture was still up.)
bg() {
  x shot >/dev/null 2>&1
  x sh -c "magick /work/screen.png -crop 900x450+340+320 +repage -unique-colors -format '%w ' info:; magick /work/screen.png -format '%[hex:u.p{400,400}]' info:" 2>/dev/null \
    | tr a-f A-F | awk '{print $1, substr($2,1,6)}'
}
wp() { x desktop-up --server "$SERVER" --room smoke "$@" >/dev/null 2>&1; }
b="$(bg)"; [ "$b" = "1 0B0D11" ] && ok "a fresh desktop is neutral: one plain dark colour, no Cathedral picture" || bad "a fresh desktop reads '$b', want '1 0B0D11'"
x grep -q 'label="Desktop"' /root/.config/openbox/menu.xml && ok "a fresh desktop has the neutral menu title" || bad "a fresh desktop has the branded menu title"
if x test -e /work/desktop-wallpaper; then bad "a wallpaper choice was saved without being asked"; else ok "no wallpaper choice is saved until one is made"; fi
wp --wallpaper cathedral
b="$(bg)"; n="${b%% *}"
if [ "${n:-0}" -gt 50 ] 2>/dev/null; then ok "control: the branded wallpaper reads as $n colours"; else bad "control: the branded wallpaper reads as '$b', want many colours"; fi
x grep -q 'label="Cathedral"' /root/.config/openbox/menu.xml && ok "the branded wallpaper brings the branded menu title" || bad "menu title not branded with --wallpaper cathedral"
wp --wallpaper neutral
b="$(bg)"; [ "$b" = "1 0B0D11" ] && ok "neutral wallpaper is one plain dark colour" || bad "neutral wallpaper reads '$b', want '1 0B0D11'"
[ "$(x cat /work/desktop-wallpaper 2>/dev/null)" = neutral ] && ok "wallpaper choice is saved" || bad "wallpaper choice not saved"
x grep -q 'label="Desktop"' /root/.config/openbox/menu.xml && ok "menu title is Desktop when not branded" || bad "menu title still branded"
wp --wallpaper '#224466'
b="$(bg)"; [ "$b" = "1 224466" ] && ok "colour wallpaper applied" || bad "colour wallpaper reads '$b', want '1 224466'"
x magick -size 320x200 xc:'#AA3311' /work/own.png >/dev/null 2>&1
wp --wallpaper /work/own.png
b="$(bg)"; [ "$b" = "1 AA3311" ] && ok "customer picture applied" || bad "customer picture reads '$b', want '1 AA3311'"
wp
b="$(bg)"; [ "$b" = "1 AA3311" ] && ok "saved wallpaper survives a plain desktop-up" || bad "saved wallpaper lost: reads '$b'"
x sh -c 'echo not-a-picture > /work/bad.png'
wp --wallpaper /work/bad.png
b="$(bg)"; [ "$b" = "1 0B0D11" ] && ok "an unreadable picture falls back to the plain base" || bad "unreadable picture reads '$b', want '1 0B0D11'"
wp --wallpaper sideways
b="$(bg)"; [ "$b" = "1 0B0D11" ] && ok "an unknown value falls back to the plain base" || bad "unknown value reads '$b', want '1 0B0D11'"
wp --wallpaper cathedral
x grep -q 'label="Cathedral"' /root/.config/openbox/menu.xml && ok "cathedral wallpaper restores the branded menu title" || bad "menu title not restored"
b="$(bg)"; n="${b%% *}"
if [ "${n:-0}" -gt 50 ] 2>/dev/null; then ok "cathedral wallpaper is back ($n colours)"; else bad "cathedral wallpaper not back: reads '$b'"; fi
# Compositor (--compositor): off unless asked for, kept like the wallpaper, and stoppable live.
# A stopped picom is reparented to the container's PID 1 (sleep infinity), which never reaps it, so it
# stays listed as a zombie. Count only live ones, as desktop-up's running() does.
picom_up() { x sh -c 'for p in $(pgrep -x picom); do s=$(sed "s/.*) //" /proc/$p/stat 2>/dev/null | cut -d" " -f1); [ -n "$s" ] && [ "$s" != Z ] && exit 0; done; exit 1' >/dev/null 2>&1; }
if x test -e /work/desktop-compositor; then bad "a compositor choice was saved without being asked"; else ok "no compositor choice is saved until one is made"; fi
picom_up && bad "picom runs on a fresh desktop" || ok "no compositor by default"
wp --compositor picom; sleep 0.5
picom_up && ok "--compositor picom starts picom" || bad "--compositor picom did not start picom"
wp; sleep 0.3
picom_up && ok "the saved compositor survives a plain desktop-up" || bad "the saved compositor was lost"
b="$(bg)"; n="${b%% *}"
if [ "${n:-0}" -gt 50 ] 2>/dev/null; then ok "the wallpaper shows under picom ($n colours)"; else bad "wallpaper under picom reads '$b'"; fi
wp --compositor none; sleep 0.3
picom_up && bad "--compositor none left picom running" || ok "--compositor none stops picom"
x desktop-up --server "$SERVER" --room smoke --compositor fancy >/dev/null 2>&1; [ $? = 2 ] && ok "desktop-up refuses an unknown compositor" || bad "desktop-up accepted --compositor fancy"
# Screenshot options for agents (shot --jpeg / --scale / --region), and what one step of an agent loop costs
# inside the room. The times are information, not a pass mark: a shared CI runner is too noisy to gate on.
# They leave out the API hop a real customer call adds.
x shot >/dev/null 2>&1; png=$(x stat -c %s /work/screen.png 2>/dev/null || echo 0)
x shot --jpeg >/dev/null 2>&1; jpg=$(x stat -c %s /work/screen.jpg 2>/dev/null || echo 0)
jm="$(x sh -c 'head -c 2 /work/screen.jpg | od -An -tx1' 2>/dev/null | tr -d ' \n')"
if [ "$jm" = ffd8 ] && [ "$jpg" -gt 1000 ] && [ "$jpg" -lt "$png" ]; then ok "shot --jpeg is a JPEG of $jpg bytes, smaller than the PNG ($png)"; else bad "shot --jpeg magic=$jm size=$jpg png=$png"; fi
x shot --jpeg 60 --scale 50 >/dev/null 2>&1
dim="$(x magick identify -format '%wx%h' /work/screen.jpg 2>/dev/null)"; half=$(x stat -c %s /work/screen.jpg 2>/dev/null || echo 0)
[ "$dim" = 640x400 ] && ok "shot --scale 50 gives 640x400 ($half bytes)" || bad "shot --scale 50 gave '$dim', want 640x400"
# shot's fast path needs scrot --thumb, PPM output and the <name>-thumb naming; say which path this image takes.
if x bash -c 'd=$(mktemp -d); DISPLAY=:1 scrot -o -t 50 "$d/f.ppm" >/dev/null 2>&1 && test -s "$d/f-thumb.ppm"'; then echo "info shot --scale uses scrot --thumb (PPM)"; else echo "info shot --scale falls back to magick on a full PNG"; fi
# --jpeg Q must hold on the scaled path: a lower quality gives a smaller file.
x shot --jpeg 30 --scale 50 >/dev/null 2>&1; lo=$(x stat -c %s /work/screen.jpg 2>/dev/null || echo 0)
x shot --jpeg 90 --scale 50 >/dev/null 2>&1; hi=$(x stat -c %s /work/screen.jpg 2>/dev/null || echo 0)
[ "$lo" -gt 0 ] && [ "$lo" -lt "$hi" ] && ok "shot --scale honours --jpeg quality ($lo B at 30, $hi B at 90)" || bad "shot --scale ignored --jpeg quality ($lo B at 30, $hi B at 90)"
x shot --region 100,100,300,200 >/dev/null 2>&1
dim="$(x magick identify -format '%wx%h' /work/screen.png 2>/dev/null)"
[ "$dim" = 300x200 ] && ok "shot --region captures the rectangle" || bad "shot --region gave '$dim', want 300x200"
x shot --scale 0 >/dev/null 2>&1 && bad "shot accepted --scale 0" || ok "shot refuses a bad --scale"
x shot --bogus >/dev/null 2>&1 && bad "shot accepted an unknown flag" || ok "shot refuses an unknown flag"
x shot --b64 2>/dev/null | tr -d '\n' | base64 -d > /tmp/smoke-shot2.png 2>/dev/null
[ "$(head -c 8 /tmp/smoke-shot2.png | od -An -tx1 | tr -d ' \n')" = 89504e470d0a1a0a ] && ok "plain shot --b64 is still a full PNG" || bad "plain shot --b64 changed"
med() { x bash -c 'for i in $(seq 15); do s=$(date +%s%N); "$@" >/dev/null 2>&1; e=$(date +%s%N); echo $(( (e-s)/1000000 )); done | sort -n | sed -n 8p' _ "$@"; }
echo "info median of 15, in the room, $SERVER under $RUNTIME: shot png $(med shot) ms ($png B); shot --jpeg $(med shot --jpeg) ms ($jpg B); shot --jpeg 60 --scale 50 $(med shot --jpeg 60 --scale 50) ms ($half B); one xdotool click $(med env DISPLAY=:1 xdotool mousemove 200 300 click 1) ms"
# Where a scaled shot spends its time: the capture, or the resize filter. Old filter vs the one shot uses.
x shot >/dev/null 2>&1
echo "info median of 15, in the room, $SERVER under $RUNTIME: magick 50% of the full PNG to JPEG, -resize $(med magick /work/screen.png -resize 50% -quality 60 /tmp/r.jpg) ms, -scale $(med magick /work/screen.png -scale 50% -quality 60 /tmp/s.jpg) ms"
# Where a click spends its time: starting xdotool and reading the keymap, or the input itself.
echo "info median of 15, in the room, $SERVER under $RUNTIME: xdotool getmouselocation (start only) $(med env DISPLAY=:1 xdotool getmouselocation) ms; mousemove $(med env DISPLAY=:1 xdotool mousemove 200 300) ms; click 1 $(med env DISPLAY=:1 xdotool click 1) ms; click --delay 0 1 (what a fused agent step sends) $(med env DISPLAY=:1 xdotool click --delay 0 1) ms"
# step: the input and the screenshot in one call.
x step --settle 50 --jpeg 60 --scale 50 -- mousemove 321 222 2>/dev/null | tr -d '\n' | base64 -d > /tmp/smoke-step.jpg 2>/dev/null
sm="$(head -c 2 /tmp/smoke-step.jpg | od -An -tx1 | tr -d ' \n')"; ss=$(stat -c %s /tmp/smoke-step.jpg 2>/dev/null || echo 0)
loc="$(x env DISPLAY=:1 xdotool getmouselocation 2>/dev/null)"
case "$loc" in *"x:321 y:222"*) lok=1 ;; *) lok=0 ;; esac
if [ "$sm" = ffd8 ] && [ "$ss" -gt 1000 ] && [ "$lok" = 1 ]; then ok "step did the input and returned a JPEG ($ss bytes) in one call"; else bad "step: magic=$sm size=$ss pointer=$loc"; fi
out="$(x step -- no-such-xdotool-command 2>/dev/null)"; rc=$?
# xdotool started, so the input may have been sent: 4 (look before repeating), and no image.
if [ "$rc" = 4 ] && [ -z "$out" ]; then ok "step prints no screenshot when the input fails (exit 4)"; else bad "step with a bad input: exit $rc, ${#out} bytes printed"; fi
x step --settle abc >/dev/null 2>&1; [ $? = 2 ] && ok "step refuses a bad --settle" || bad "step accepted a bad --settle"
# settle: what `step --settle auto` runs the input through. It baselines the screen before the input,
# then waits by rule: a press (buttons 1 to 3, Return) never returns before 300 ms; other input returns 50 ms
# after the screen's answer stops changing, or at 300 ms with no change; never more than 1 s. Times are taken
# inside the room, so docker exec start-up is not counted. Small X clients the checks run in the room
# (python3 and libX11 are in the image), each with a grey 320x200 window at 700,450:
#   draw.py SECONDS        repaints every 10 ms (the screen never goes quiet)
#   react.py DELAY_MS SEC  turns magenta, then cyan, DELAY_MS after each pointer move
#   ui.py SECONDS          a button (not managed by the window manager, so it stays at 700,450 and keeps the
#                          keyboard): a press turns it olive, a release yellow, both at once, and the page
#                          (magenta) comes 200 ms after the release, as a link shows :active, fires on
#                          release and paints its page after the network; a key or a move repaints at once
docker exec -i "$cid" sh -c 'cat > /tmp/xlib.py' <<'PY'
import ctypes
x = ctypes.CDLL("libX11.so.6")
P, U, I = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int
x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = P, [ctypes.c_char_p]
x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = U, [P]
x.XCreateSimpleWindow.restype = U
x.XCreateSimpleWindow.argtypes = [P, U, I, I, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, U, U]
x.XMapRaised.argtypes = [P, U]
x.XDefaultGC.restype, x.XDefaultGC.argtypes = P, [P, I]
x.XSetForeground.argtypes = [P, P, U]
x.XFillRectangle.argtypes = [P, U, P, I, I, ctypes.c_uint, ctypes.c_uint]
for f in ("XFlush", "XPending", "XConnectionNumber"):
    getattr(x, f).argtypes = [P]
x.XNextEvent.argtypes = [P, P]
x.XSelectInput.argtypes = [P, U, ctypes.c_long]
x.XSetInputFocus.argtypes = [P, U, I, U]
R = ctypes.POINTER(U); N = ctypes.POINTER(I)
x.XQueryPointer.argtypes = [P, U, R, R, N, N, N, N, ctypes.POINTER(ctypes.c_uint)]
class Attrs(ctypes.Structure):  # XSetWindowAttributes
    _fields_ = [("background_pixmap", U), ("background_pixel", U), ("border_pixmap", U), ("border_pixel", U),
                ("bit_gravity", I), ("win_gravity", I), ("backing_store", I), ("backing_planes", U),
                ("backing_pixel", U), ("save_under", I), ("event_mask", ctypes.c_long),
                ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", I), ("colormap", U), ("cursor", U)]
x.XChangeWindowAttributes.argtypes = [P, U, U, ctypes.POINTER(Attrs)]
d = x.XOpenDisplay(b":1")
root = x.XDefaultRootWindow(d)
gc = x.XDefaultGC(d, 0)
def window(mask=0, override=False):
    w = x.XCreateSimpleWindow(d, root, 700, 450, 320, 200, 0, 0, 0x808080)
    if override:
        x.XChangeWindowAttributes(d, w, 1 << 9, ctypes.byref(Attrs(override_redirect=1)))  # CWOverrideRedirect
    if mask:
        x.XSelectInput(d, w, mask)
    x.XMapRaised(d, w)
    x.XFlush(d)
    return w
def fill(w, colour):
    x.XSetForeground(d, gc, colour)
    x.XFillRectangle(d, w, gc, 0, 0, 320, 200)
    x.XFlush(d)
def pointer():
    r, c, a, b, e, f, m = U(), U(), I(), I(), I(), I(), ctypes.c_uint()
    x.XQueryPointer(d, root, r, c, a, b, e, f, m)
    return a.value, b.value
PY
docker exec -i "$cid" sh -c 'cat > /tmp/draw.py' <<'PY'
import sys, time
sys.path.insert(0, "/tmp")
from xlib import window, fill
w = window()
end, i = time.monotonic() + float(sys.argv[1]), 0
while time.monotonic() < end:
    fill(w, (i * 0x0a0703) & 0xFFFFFF)
    i += 1
    time.sleep(0.01)
PY
docker exec -i "$cid" sh -c 'cat > /tmp/react.py' <<'PY'
import sys, time
sys.path.insert(0, "/tmp")
from xlib import window, fill, pointer
w = window()
delay, end = int(sys.argv[1]) / 1000.0, time.monotonic() + float(sys.argv[2])
last, n = pointer(), 0
while time.monotonic() < end:
    p = pointer()
    if p != last:
        last = p
        time.sleep(delay)
        fill(w, (0xFF00FF, 0x00FFFF)[n % 2])
        n += 1
    time.sleep(0.002)
PY
docker exec -i "$cid" sh -c 'cat > /tmp/ui.py' <<'PY'
import ctypes, select, sys, time
sys.path.insert(0, "/tmp")
from xlib import x, d, window, fill
w = window(mask=1 | 4 | 8 | 64, override=True)  # KeyPress, ButtonPress, ButtonRelease, PointerMotion
x.XSetInputFocus(d, w, 2, 0)  # RevertToParent, CurrentTime
x.XFlush(d)
ev, fd = ctypes.create_string_buffer(192), x.XConnectionNumber(d)
end, page, n = time.monotonic() + float(sys.argv[1]), None, 0
while time.monotonic() < end:
    while x.XPending(d) > 0:
        x.XNextEvent(d, ev)
        kind = ctypes.c_int.from_buffer(ev).value
        if kind == 4:  # ButtonPress: :active at once
            fill(w, 0x808000)
        elif kind == 5:  # ButtonRelease: the click fires, repaints at once, its page 200 ms later
            fill(w, 0xFFFF00)
            page = time.monotonic() + 0.2
        elif kind in (2, 6):  # KeyPress, MotionNotify: answered at once
            n += 1
            fill(w, (0x00FF00, 0x0000FF)[n % 2])
    if page is not None and time.monotonic() >= page:
        fill(w, 0xFF00FF)
        page = None
    wake = min(end, page) if page is not None else end
    select.select([fd], [], [], max(0.0, min(wake - time.monotonic(), 0.05)))
PY
st="$(x bash -c 's=$(date +%s%N); settle --verbose 2>&1; echo "rc=$? ms=$(( ($(date +%s%N) - s) / 1000000 ))"' 2>/dev/null)"
src="$(echo "$st" | sed -n 's/^rc=\([0-9]*\) ms=.*/\1/p')"; sms="$(echo "$st" | sed -n 's/^rc=[0-9]* ms=\([0-9]*\)$/\1/p')"
# Nothing changes, so the floor (result=floor); a clock or a caret that blinks would end it as quiet sooner.
case "$st" in *"result=floor"*|*"result=quiet"*) fl=1 ;; *) fl=0 ;; esac
if [ "$src" = 0 ] && [ "$fl" = 1 ] && [ "$sms" -lt 1200 ] 2>/dev/null; then ok "settle on an idle desktop returns in $sms ms ($(echo "$st" | head -1))"; else bad "settle on an idle desktop: $st"; fi
# The screen never goes quiet: settle must wait to its cap, not return early.
busy="$(x bash -c 'export DISPLAY=:1; python3 -IS /tmp/draw.py 3 & sleep 1; settle --verbose 2>&1; wait' 2>&1)"
case "$busy" in *"result=cap"*) ok "settle waits to its cap while a window keeps drawing ($busy)" ;; *) bad "settle while a window keeps drawing said '$busy', want result=cap" ;; esac
x settle --quiet abc >/dev/null 2>&1; [ $? = 2 ] && ok "settle refuses a bad flag" || bad "settle accepted a bad flag"
# The answer comes late (a link whose page paints after the network): the window turns magenta 200 ms after
# the pointer moves. step must not return the old screen. Full-size PNG so the colour is exact.
late="$(x bash -c 'export DISPLAY=:1; python3 -IS /tmp/react.py 200 4 & sleep 1
  shot >/dev/null 2>&1; magick /work/screen.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-before"
  step --settle auto -- mousemove_relative 3 0 2>/tmp/step.err | tr -d "\n" | base64 -d > /tmp/late.png
  echo "rc=${PIPESTATUS[0]}"; cat /tmp/step.err
  magick /tmp/late.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-after"; wait' 2>&1)"
lms="$(echo "$late" | sed -n 's/.*settle_ms=\([0-9]*\).*/\1/p' | head -1)"; lev="$(echo "$late" | sed -n 's/.*damage_events=\([0-9]*\).*/\1/p' | head -1)"
case "$late" in *magenta-before*) lb=1 ;; *) lb=0 ;; esac
case "$late" in *magenta-after*) la=1 ;; *) la=0 ;; esac
if [ "$lb" = 0 ] && [ "$la" = 1 ] && [ "${lms:-0}" -ge 200 ] && [ "${lev:-0}" -ge 1 ]; then
  ok "step --settle auto waits for a paint 200 ms after the input ($(echo "$late" | grep settle_ms))"
else bad "step --settle auto missed a paint 200 ms after the input: $(echo "$late" | tr '\n' ' ')"; fi
x step --settle auto --jpeg 60 --scale 50 -- mousemove 333 244 2>/dev/null | tr -d '\n' | base64 -d > /tmp/smoke-auto.jpg 2>/dev/null
am="$(head -c 2 /tmp/smoke-auto.jpg | od -An -tx1 | tr -d ' \n')"; loc="$(x env DISPLAY=:1 xdotool getmouselocation 2>/dev/null)"
case "$loc" in *"x:333 y:244"*) alok=1 ;; *) alok=0 ;; esac
if [ "$am" = ffd8 ] && [ "$alok" = 1 ]; then ok "step --settle auto did the input and returned a JPEG"; else bad "step --settle auto: magic=$am pointer=$loc"; fi
nw="$(x bash -c 's=$(date +%s%N); step --settle auto -- >/dev/null 2>/tmp/nw.err; echo "rc=$? ms=$(( ($(date +%s%N) - s) / 1000000 ))"; cat /tmp/nw.err' 2>&1)"
case "$nw" in "rc=0 "*) [ -z "$(echo "$nw" | sed 1d)" ] && nwok=1 || nwok=0 ;; *) nwok=0 ;; esac
if [ "$nwok" = 1 ]; then ok "step --settle auto with no input does not wait ($(echo "$nw" | head -1))"; else bad "step --settle auto with no input: $nw"; fi
out="$(x step --settle auto -- no-such-xdotool-command 2>/dev/null)"; rc=$?
if [ "$rc" = 4 ] && [ -z "$out" ]; then ok "step --settle auto prints no screenshot when the input fails (exit 4)"; else bad "step --settle auto with a bad input: exit $rc, ${#out} bytes printed"; fi
# A capture that fails must fail the call and print nothing, never an earlier screenshot: scrot and
# import that always fail, after a good shot has left /work/screen.png behind. step has sent its input
# by then, so it exits 4.
cap="$(x bash -c 'shot >/dev/null 2>&1; mkdir -p /tmp/nocap; for t in scrot import; do printf "#!/bin/sh\nexit 1\n" > /tmp/nocap/$t; chmod +x /tmp/nocap/$t; done
  PATH=/tmp/nocap:$PATH shot --b64 >/tmp/cap.out 2>/dev/null; echo "shot rc=$? bytes=$(wc -c < /tmp/cap.out)"
  PATH=/tmp/nocap:$PATH step --settle 0 -- mousemove_relative 1 0 >/tmp/cap.out 2>/dev/null; echo "step rc=$? bytes=$(wc -c < /tmp/cap.out)"' 2>&1 | tr '\n' ' ')"
case "$cap" in "shot rc=1 bytes=0 step rc=4 bytes=0 ") ok "a failed capture prints no image ($cap)" ;; *) bad "a failed capture: $cap" ;; esac
# Exit 3 only when nothing can have been sent: here xdotool (and settle) cannot be found at all.
ns="$(x bash -c 'p=$(command -v step); for s in auto 300; do PATH=/nonexistent "$p" --settle $s -- key a >/tmp/ns.out 2>/dev/null; echo "$s rc=$? bytes=$(wc -c < /tmp/ns.out)"; done' 2>&1 | tr '\n' ' ')"
case "$ns" in "auto rc=3 bytes=0 300 rc=3 bytes=0 ") ok "step exits 3 with no image when xdotool cannot start ($ns)" ;; *) bad "step when xdotool cannot start: $ns" ;; esac
# A click whose page comes late: the button repaints at once (press and release) and turns magenta 200 ms
# after the release. The fixed 300 ms wait catches the page, so auto must too: not stop at the repaint.
pr="$(x bash -c 'export DISPLAY=:1; python3 -IS /tmp/ui.py 4 & sleep 1
  shot >/dev/null 2>&1; magick /work/screen.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-before"
  step --settle auto -- mousemove 860 550 click --delay 0 1 2>/tmp/step.err | tr -d "\n" | base64 -d > /tmp/press.png
  cat /tmp/step.err
  magick /tmp/press.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-after"; wait' 2>&1)"
pms="$(echo "$pr" | sed -n 's/.*settle_ms=\([0-9]*\).*/\1/p' | head -1)"
case "$pr" in *magenta-before*) pb=1 ;; *) pb=0 ;; esac
case "$pr" in *magenta-after*) pa=1 ;; *) pa=0 ;; esac
case "$pr" in *rule=press*) prl=1 ;; *) prl=0 ;; esac
if [ "$pb" = 0 ] && [ "$pa" = 1 ] && [ "$prl" = 1 ] && [ "${pms:-0}" -ge 300 ]; then
  ok "step --settle auto waits past an instant :active repaint for a page 200 ms after a click ($(echo "$pr" | grep settle_ms))"
else bad "step --settle auto returned before the page after a click: $(echo "$pr" | tr '\n' ' ')"; fi
# The same with the release as its own step (the agent sends left_mouse_up alone; links fire on release).
up="$(x bash -c 'export DISPLAY=:1; python3 -IS /tmp/ui.py 4 & sleep 1
  xdotool mousemove 860 550 mousedown 1; sleep 0.3
  shot >/dev/null 2>&1; magick /work/screen.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-before"
  step --settle auto -- mouseup 1 2>/tmp/step.err | tr -d "\n" | base64 -d > /tmp/up.png
  cat /tmp/step.err
  magick /tmp/up.png -format %c histogram:info:- | grep -qi "#FF00FF" && echo "magenta-after"; wait' 2>&1)"
ums="$(echo "$up" | sed -n 's/.*settle_ms=\([0-9]*\).*/\1/p' | head -1)"
case "$up" in *magenta-before*) ub=1 ;; *) ub=0 ;; esac
case "$up" in *magenta-after*) ua=1 ;; *) ua=0 ;; esac
case "$up" in *rule=press*) url=1 ;; *) url=0 ;; esac
if [ "$ub" = 0 ] && [ "$ua" = 1 ] && [ "$url" = 1 ] && [ "${ums:-0}" -ge 300 ]; then
  ok "step --settle auto waits for a page 200 ms after a mouseup step ($(echo "$up" | grep settle_ms))"
else bad "step --settle auto returned before the page after a mouseup step: $(echo "$up" | tr '\n' ' ')"; fi
# Medians against the old fixed wait, by kind of input: a click on the button (press rule), a navigation
# key and typed text it answers at once (fast rule), and a move nothing answers (fast rule, floor).
x bash -c 'export DISPLAY=:1; setsid python3 -IS /tmp/ui.py 120 >/dev/null 2>&1 < /dev/null & sleep 1'
pair() { echo "auto $(med step --settle auto --jpeg 60 --scale 50 -- "$@") ms, 300 $(med step --settle 300 --jpeg 60 --scale 50 -- "$@") ms"; }
m_click="$(pair mousemove 860 550 click --delay 0 1)"
m_key="$(pair key Down)"
m_type="$(pair type --delay 12 -- ab)"
x pkill -f /tmp/ui.py >/dev/null 2>&1; sleep 0.5
m_idle="$(pair mousemove_relative 1 0)"
echo "info median of 15, in the room, $SERVER under $RUNTIME: click $m_click; key $m_key; type $m_type; idle (nothing answers) $m_idle"
two() { x bash -c 'for i in $(seq 15); do s=$(date +%s%N); env DISPLAY=:1 xdotool mousemove 200 300 click 1 >/dev/null 2>&1; shot --jpeg 60 --scale 50 >/dev/null 2>&1; e=$(date +%s%N); echo $(( (e-s)/1000000 )); done | sort -n | sed -n 8p'; }
echo "info median of 15, in the room, $SERVER under $RUNTIME: click then screenshot as two commands $(two) ms; step --settle 0 (one command) $(med step --settle 0 --jpeg 60 --scale 50 -- mousemove 200 300 click 1) ms. Through the API each command is also one exec round trip, which this does not measure"
# Asking for the other display server on a running desktop must refuse and leave everything as it was.
oth=kasm; [ "$SERVER" = kasm ] && oth=tigervnc
x desktop-up --server "$oth" --room smoke >/dev/null 2>&1; rc=$?
[ "$rc" = 2 ] && ok "switching to --server $oth on a running desktop is refused" || bad "switching to --server $oth exited $rc, want 2"
x desktop-up --server "$oth" --restart --room smoke >/dev/null 2>&1; rc=$?
[ "$rc" = 2 ] && ok "the same with --restart is refused" || bad "switching with --restart exited $rc, want 2"
[ "$(x cat /run/desktop/state 2>/dev/null)" = ready ] && ok "state is still ready after the refusals" || bad "state changed after a refused switch"
if [ "$SERVER" = kasm ]; then c="$(code -u "cathedral:$pw" http://127.0.0.1:6080/)"; else c="$(code http://127.0.0.1:6080/)"; fi
[ "$c" = 200 ] && ok "the viewer still answers after the refusals" || bad "the viewer answered $c after a refused switch"
# A second call must be a no-op, as the API's start exec may run twice.
x desktop-up --server "$SERVER" --room smoke >/dev/null 2>&1 && ok "second desktop-up is harmless" || bad "second desktop-up failed"
x env DISPLAY=:1 xdpyinfo >/dev/null 2>&1 && ok "display survives the second call" || bad "display gone after the second call"
if [ "$fail" != 0 ]; then
  echo "---- logs"; for f in kasmvnc tigervnc xvfb x11vnc websockify openbox; do echo "## $f"; x sh -c "tail -n 40 /run/desktop/$f.log 2>/dev/null"; done
fi
exit "$fail"
