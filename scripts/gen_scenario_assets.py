# -*- coding: utf-8 -*-
"""场景化测试附件生成器：四类附件各带"特殊用途"形态，输出到 .local/scenario-assets/。"""
import csv
import json
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import imageio_ffmpeg
import numpy as np

OUT = Path(".local/scenario-assets")
OUT.mkdir(parents=True, exist_ok=True)
FONT = "C:/Windows/Fonts/msyh.ttc"


def gen_csvs():
    # 课程表：中文+空值+数字混合（数据源形态）
    rows = [
        ["节次", "周一", "周二", "周三", "周四", "周五"],
        ["第1节", "高等数学", "大学英语", "", "数据结构", "高等数学"],
        ["第2节", "高等数学", "大学英语", "操作系统", "数据结构", ""],
        ["第3节", "线性代数", "", "操作系统", "计算机网络", "体育"],
        ["第4节", "线性代数", "软件工程", "数据库原理", "计算机网络", "体育"],
        ["第5节", "", "软件工程", "数据库原理", "", "电路实验"],
    ]
    with open(OUT / "schedule.csv", "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)
    # 传感器时序：数字统计形态，含缺失
    with open(OUT / "sensor.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["时间", "温度", "湿度", "PM25"])
        for i in range(12):
            t = f"{8 + i // 2}:{(i % 2) * 30:02d}"
            w.writerow([t, round(22 + i * 0.4, 1), 55 + (i % 4), "" if i == 5 else 30 + i])


def gen_texts():
    theme = {
        "title": "机房状态",
        "colors": {"primary": "#1e88e5", "warn": "#fb8c00", "bg": "#101522"},
        "items": [
            {"name": "CPU 负载", "value": "62%", "level": "warn"},
            {"name": "内存占用", "value": "41%", "level": "ok"},
            {"name": "磁盘剩余", "value": "120G", "level": "ok"},
        ],
        "refresh_seconds": 0,
    }
    (OUT / "theme.json").write_text(json.dumps(theme, ensure_ascii=False, indent=2), encoding="utf-8")
    css = """.panel { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; padding: 10px; }
.card { border-radius: 12px; background: linear-gradient(135deg, #6a11cb, #2575fc); color: #fff; padding: 12px; }
.card .num { font-size: 28px; font-weight: 700; }
.card .label { font-size: 12px; opacity: .8; }
"""
    (OUT / "panel_style.css").write_text(css, encoding="utf-8")
    notes = (
        ".widget-spec {\n  要求：2x2 网格；上半部分显示当前时间（24 小时制，冒号分隔）；\n"
        "  下半部分两行：行1 显示“待办 6 项”，行2 显示“电量 85%”；\n  禁止联网请求；字体等宽数字。\n}"
    )
    (OUT / "widget_spec.txt").write_text(notes, encoding="utf-8")


def gen_images():
    f28 = ImageFont.truetype(FONT, 28)
    f20 = ImageFont.truetype(FONT, 20)
    # 底图：竖向渐变 + 标题字（visual_reference / 底图形态）
    im = Image.new("RGB", (400, 240))
    px = im.load()
    for y in range(240):
        for x in range(400):
            px[x, y] = (30 + x // 8, 60 + y // 4, 140 - x // 10)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([24, 80, 376, 160], 16, fill=(255, 255, 255, 230))
    d.text((48, 100), "今日待办 6 项", font=f28, fill=(20, 30, 60))
    d.text((48, 178), " WidgetPilot 场景测试底图", font=f20, fill=(230, 235, 250))
    im.save(OUT / "banner.png")
    # OCR 告示：白底黑字大号中文（content_extraction/OCR 形态）
    note = Image.new("RGB", (360, 200), (248, 248, 244))
    d2 = ImageDraw.Draw(note)
    d2.text((30, 30), "二楼会议室", font=f28, fill=(20, 20, 20))
    d2.text((30, 90), "14:00 项目例会", font=f28, fill=(20, 20, 20))
    d2.text((30, 150), "请携带笔记本", font=f20, fill=(70, 70, 70))
    note.save(OUT / "meeting_note.png")


def gen_video():
    # 3 秒 320x240，帧号烧录（frame_at 断言“第 N 秒画面”）
    frames = []
    for i in range(24):  # 8fps x 3s
        arr = np.zeros((240, 320, 3), dtype=np.uint8)
        arr[:, :, 0] = (i * 10) % 255
        arr[:, :, 2] = 200 - i * 6
        im = Image.fromarray(arr)
        d = ImageDraw.Draw(im)
        d.text((110, 100), f"SEC {i // 8 + 1}", font=ImageFont.truetype(FONT, 32), fill=(255, 255, 120))
        frames.append(np.asarray(im))
    writer = imageio_ffmpeg.write_frames(str(OUT / "clip.mp4"), (320, 240), fps=8, quality=7)
    writer.send(None)
    for f in frames:
        writer.send(f)
    writer.close()


if __name__ == "__main__":
    gen_csvs(); gen_texts(); gen_images(); gen_video()
    for p in sorted(OUT.iterdir()):
        print(p.name, p.stat().st_size)
