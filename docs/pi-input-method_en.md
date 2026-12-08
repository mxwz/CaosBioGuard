# Chinese IME on Raspberry Pi (fcitx4)

The Pi already has `fcitx4 + fcitx-pinyin/sunpinyin/googlepinyin + qt5/qt6 frontend` installed; what is missing is the "session environment variables" and "autostart":

[**简体中文**](pi-input-method.md) | [**English**](pi-input-method_en.md)

1. In the graphical-session branch, `deploy/pi/run_all.sh` exports `GTK_IM_MODULE=fcitx`, `QT_IM_MODULE=fcitx` and `XMODIFIERS=@im=fcitx`, and makes sure `fcitx -d` is running. If a Qt program is launched over SSH without these three variables, text fields only accept English.
2. `~/.config/autostart/fcitx.desktop` guarantees startup on boot.
3. Usage: with focus in a text field, press `Ctrl+Space` to toggle Chinese/English; `fcitx-remote` returns `2` when active (`0` off, `1` not activated).

Verification script: start a `QLineEdit` in the same environment, inject `Ctrl+Space` + `yanghaiqi` + space via XTEST; if Chinese appears on screen the chain works (measured output `样还其`, showing the IME itself works and candidate selection needs manual operation).
