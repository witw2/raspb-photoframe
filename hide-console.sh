#!/bin/sh
# Run as root by photoframe.service:  hide-console.sh start | stop
#
# The slideshow draws on the same framebuffer as the Linux text console, so the
# console's blinking cursor and anything printed there (like the login prompt
# "My IP address is ... raspberry login:") would show on top of the photos.
#
# start: detach the text console from the screen (unbind fbcon), so nothing can
#        draw over the slideshow; also hide the cursor as a fallback.
# stop:  give the screen back to the text console (keyboard + TV still work for
#        troubleshooting when the slideshow is stopped).

if [ "$1" = "stop" ]; then BIND=1; else BIND=0; fi

for vc in /sys/class/vtconsole/vtcon*; do
  if grep -qi "frame buffer" "$vc/name" 2>/dev/null; then
    echo "$BIND" > "$vc/bind" 2>/dev/null
  fi
done

if [ "$BIND" = 0 ]; then
  echo 0 > /sys/class/graphics/fbcon/cursor_blink 2>/dev/null
  for t in /dev/tty1 /dev/tty0; do
    # \033[?25l = hide cursor, \033[9;0] = never blank the screen
    if printf '\033[?25l\033[9;0]' > "$t" 2>/dev/null; then
      break
    fi
  done
fi
exit 0
