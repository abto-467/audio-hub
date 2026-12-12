# -*- coding: utf-8 -*-
"""生成应用图标 + 开始菜单快捷方式（一次性运行）。

PowerShell 在本机被安全策略拦住了 COM 实例化，所以用 pywin32 建 .lnk。
"""

import os
import sys

from PIL import Image, ImageDraw

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(BASE, "assets")
ICO = os.path.join(ASSETS, "audio_hub.ico")
PYW = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
if not os.path.exists(PYW):
    PYW = sys.executable
TARGET = os.path.join(BASE, "audio_hub.py")


def rrect(d, box, r, fill):
    d.rounded_rectangle(box, radius=r, fill=fill)


def make_icon():
    os.makedirs(ASSETS, exist_ok=True)
    S = 4
    N = 256 * S
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 渐变底：竖直方向 蓝 -> 青
    grad = Image.new("RGB", (N, N))
    gd = ImageDraw.Draw(grad)
    top, bot = (63, 141, 255), (31, 209, 165)
    for i in range(N):
        t = i / (N - 1)
        gd.line([(0, i), (N, i)],
                fill=tuple(int(top[k] + (bot[k] - top[k]) * t) for k in range(3)))
    mask = Image.new("L", (N, N), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, N - 1, N - 1], radius=int(56 * S), fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)

    # 喇叭
    p = lambda pts: [(x * S, y * S) for x, y in pts]
    d.polygon(p([(68, 106), (98, 106), (132, 76), (132, 180), (98, 150), (68, 150)]),
              fill=(255, 255, 255, 255))
    # 两道声波
    for r, w in ((30, 9), (52, 9)):
        d.arc([(132 - r) * S, (128 - r) * S, (132 + r) * S, (128 + r) * S],
              start=-52, end=52, fill=(255, 255, 255, 255), width=w * S)

    img = img.resize((256, 256), Image.LANCZOS)
    img.save(ICO, format="ICO",
             sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    return ICO


def make_shortcut(path):
    import win32com.client
    shell = win32com.client.Dispatch("WScript.Shell")
    lnk = shell.CreateShortCut(path)
    lnk.TargetPath = PYW
    lnk.Arguments = '"%s"' % TARGET
    lnk.WorkingDirectory = BASE
    lnk.IconLocation = ICO + ",0"
    lnk.Description = "音频路由：平板音频转发与音量面板"
    lnk.WindowStyle = 7  # 最小化，配合 pythonw 全程无窗口
    lnk.Save()


def main():
    make_icon()
    print("icon:", ICO, os.path.getsize(ICO), "bytes")

    programs = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows",
                            "Start Menu", "Programs")
    lnk1 = os.path.join(programs, "音频路由.lnk")
    make_shortcut(lnk1)
    print("startmenu:", lnk1, os.path.exists(lnk1))

    if "--desktop" in sys.argv[1:]:
        desk = os.path.join(os.environ["USERPROFILE"], "Desktop", "音频路由.lnk")
        try:
            make_shortcut(desk)
            print("desktop:", desk, os.path.exists(desk))
        except Exception as e:
            print("desktop 跳过:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
