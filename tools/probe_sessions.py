# -*- coding: utf-8 -*-
from pycaw.pycaw import AudioUtilities

print("%-24s %-8s %-10s %s" % ("进程", "PID", "音量", "状态"))
print("-" * 60)
for s in AudioUtilities.GetAllSessions():
    p = s.Process
    if not p:
        continue
    try:
        vol = s.SimpleAudioVolume.GetMasterVolume() if s.SimpleAudioVolume else -1
        mute = s.SimpleAudioVolume.GetMute() if s.SimpleAudioVolume else None
    except Exception:
        vol, mute = -1, None
    try:
        name = p.name()
    except Exception:
        name = "?"
    print("%-24s %-8s %-10s state=%s mute=%s" % (name, p.pid, round(vol, 3), s.State, mute))
