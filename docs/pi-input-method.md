# 树莓派中文输入法（fcitx4）

[**简体中文**](pi-input-method.md) | [**English**](pi-input-method_en.md)

Pi 上已装 `fcitx4 + fcitx-pinyin/sunpinyin/googlepinyin + qt5/qt6 frontend`，缺的是「会话环境变量」和「自启」：

1. `deploy/pi/run_all.sh` 在图形会话分支导出 `GTK_IM_MODULE=fcitx`、`QT_IM_MODULE=fcitx`、`XMODIFIERS=@im=fcitx`，并确保 `fcitx -d` 在跑。
   从 SSH 拉起 Qt 程序时如果不带这三个变量，输入框只能打英文。
2. `~/.config/autostart/fcitx.desktop` 保证开机自启。
3. 使用：焦点在输入框，按 `Ctrl+Space` 切换中英；`fcitx-remote` 返回 `2` 表示已激活（`0` 关闭、`1` 未激活）。

验证脚本：以同样环境启动一个 `QLineEdit`，用 XTEST 注入 `Ctrl+Space` + `yanghaiqi` + 空格，能上屏中文即链路正常（实测输出 `样还其`，说明输入法本身可用，候选词选择需人工操作）。
