"""Generate deterministic engineering/research test samples for Phase 1 E2E evaluation."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile
import wave

from PIL import Image, ImageDraw, ImageFont

SAMPLES_DIR = Path(__file__).resolve().parent
FONT_DIR = Path("C:/Windows/Fonts")


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    path = FONT_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"Missing required system font: {path}")
    return ImageFont.truetype(str(path), size)


def generate_motor_diagram(path: Path) -> None:
    width, height = 1400, 900
    img = Image.new("RGB", (width, height), "#F8FAFC")
    draw = ImageDraw.Draw(img)

    title_font = _font("msyhbd.ttc", 30)
    sub_font = _font("msyh.ttc", 19)
    label_font = _font("msyhbd.ttc", 18)
    small_font = _font("msyh.ttc", 15)
    mono_font = _font("consolab.ttf", 17)

    # Header bar
    draw.rectangle((0, 0, width, 86), fill="#0F172A")
    draw.text((38, 22), "永磁同步电机 (PMSM) 结构剖面与驱动示意图", font=title_font, fill="#F8FAFC")
    draw.text((38, 60), "Permanent Magnet Synchronous Motor Cross-Section & Closed-Loop Architecture", font=small_font, fill="#94A3B8")

    # Left panel: radial cross-section
    draw.rounded_rectangle((34, 112, 740, 860), radius=16, fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw.text((56, 130), "径向截面结构 (Radial Cross-Section)", font=label_font, fill="#1E293B")

    cx, cy = 385, 495
    # Housing
    draw.ellipse((cx - 245, cy - 245, cx + 245, cy + 245), fill="#475569", outline="#1E293B", width=3)
    # Stator core
    draw.ellipse((cx - 210, cy - 210, cx + 210, cy + 210), fill="#93C5FD", outline="#1D4ED8", width=3)
    # Inner stator bore
    draw.ellipse((cx - 135, cy - 135, cx + 135, cy + 135), fill="#FFFFFF", outline="#1D4ED8", width=2)

    # 12 stator teeth + 3-phase windings (U/V/W)
    phase_colors = ["#EA580C", "#16A34A", "#9333EA"]
    phase_names = ["U", "V", "W"]
    for i in range(12):
        angle = math.radians(i * 30)
        r_mid = 166
        wx = cx + r_mid * math.cos(angle)
        wy = cy + r_mid * math.sin(angle)
        color = phase_colors[i % 3]
        draw.ellipse((wx - 16, wy - 16, wx + 16, wy + 16), fill=color, outline="#0F172A", width=2)
        draw.text((wx - 6, wy - 10), phase_names[i % 3], font=small_font, fill="#FFFFFF")

    # Air gap ring (white between r=135 and r=118)
    draw.ellipse((cx - 118, cy - 118, cx + 118, cy + 118), fill="#E2E8F0", outline="#64748B", width=2)

    # 8 Permanent magnets (N/S alternating) on rotor surface
    for i in range(8):
        start_deg = i * 45 + 3
        end_deg = (i + 1) * 45 - 3
        is_n = (i % 2 == 0)
        fill = "#DC2626" if is_n else "#2563EB"
        draw.pieslice((cx - 116, cy - 116, cx + 116, cy + 116), start=start_deg, end=end_deg, fill=fill, outline="#0F172A", width=2)
        mid_rad = math.radians((start_deg + end_deg) / 2)
        tx = cx + 96 * math.cos(mid_rad)
        ty = cy + 96 * math.sin(mid_rad)
        draw.text((tx - 6, ty - 10), "N" if is_n else "S", font=small_font, fill="#FFFFFF")

    # Rotor iron core
    draw.ellipse((cx - 76, cy - 76, cx + 76, cy + 76), fill="#94A3B8", outline="#334155", width=2)
    # Shaft
    draw.ellipse((cx - 32, cy - 32, cx + 32, cy + 32), fill="#334155", outline="#0F172A", width=3)

    # Callout annotations on left diagram (dynamic box width, no clipping)
    callouts = [
        ((cx - 180, cy - 155), (56, 185), "机壳 Housing"),
        ((cx + 150, cy - 140), (508, 185), "定子铁心 Stator Core"),
        ((cx + 166, cy), (492, 325), "三相绕组 Windings (U/V/W)"),
        ((cx + 126, cy + 45), (510, 635), "气隙 Air Gap (0.8 mm)"),
        ((cx + 76, cy + 76), (488, 745), "永磁体 Permanent Magnet"),
        ((cx - 32, cy + 88), (56, 745), "转子铁心 Rotor Core"),
        ((cx - 24, cy), (56, 635), "转轴 Shaft"),
    ]
    for target, text_pos, text in callouts:
        tb = draw.textbbox((text_pos[0], text_pos[1]), text, font=small_font)
        box_w = (tb[2] - tb[0]) + 16
        anchor_x = text_pos[0] + box_w // 2
        anchor_y = text_pos[1] + 12
        draw.line((target[0], target[1], anchor_x, anchor_y), fill="#0F172A", width=2)
        draw.ellipse((target[0] - 4, target[1] - 4, target[0] + 4, target[1] + 4), fill="#0F172A")
        draw.rounded_rectangle((text_pos[0] - 8, text_pos[1] - 4, text_pos[0] + box_w - 4, text_pos[1] + 26), radius=6, fill="#F1F5F9", outline="#94A3B8")
        draw.text((text_pos[0], text_pos[1]), text, font=small_font, fill="#0F172A")

    # Right panel: axial & feedback loop
    draw.rounded_rectangle((766, 112, 1366, 860), radius=16, fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw.text((788, 130), "轴向机电与反馈控制链路 (Drive & Feedback Loop)", font=label_font, fill="#1E293B")

    # Boxes on right
    def box(xy, title, sub, fill="#EFF6FF", border="#2563EB"):
        draw.rounded_rectangle(xy, radius=10, fill=fill, outline=border, width=2)
        draw.text((xy[0] + 12, xy[1] + 14), title, font=label_font, fill="#0F172A")
        draw.text((xy[0] + 12, xy[1] + 46), sub, font=small_font, fill="#334155")

    box((796, 210, 1068, 295), "三相逆变器 Inverter", "PWM 驱动电流 Ia, Ib, Ic", "#FFF7ED", "#EA580C")
    box((1110, 210, 1344, 295), "控制器 Controller", "FOC / PID 速度电流双闭环", "#F0FDF4", "#16A34A")
    box((796, 410, 1104, 520), "电机本体 PMSM", "定子磁场与转子永磁体耦合", "#EFF6FF", "#2563EB")
    box((1144, 415, 1344, 515), "负载联轴器 Load", "输出转矩 Te 与转速 ωm", "#F8FAFC", "#475569")
    box((796, 640, 1104, 730), "光电编码器 Encoder", "检测转子位置 θe 与转速反馈", "#FAF5FF", "#9333EA")
    box((1144, 640, 1344, 730), "滚珠轴承 Bearing", "支撑转轴低摩擦旋转", "#F8FAFC", "#475569")

    # Arrows
    # Controller -> Inverter
    draw.line((1110, 252, 1068, 252), fill="#0F172A", width=3)
    draw.polygon([(1068, 252), (1080, 245), (1080, 259)], fill="#0F172A")
    # Inverter -> Motor
    draw.line((932, 295, 932, 410), fill="#EA580C", width=3)
    draw.polygon([(932, 410), (925, 398), (939, 398)], fill="#EA580C")
    draw.text((942, 342), "三相电流 U/V/W", font=small_font, fill="#C2410C")
    # Motor -> Load
    draw.line((1104, 465, 1144, 465), fill="#0F172A", width=3)
    draw.polygon([(1144, 465), (1132, 458), (1132, 472)], fill="#0F172A")
    # Motor -> Encoder (shaft)
    draw.line((950, 520, 950, 640), fill="#334155", width=3)
    draw.text((960, 570), "转轴机械连接", font=small_font, fill="#334155")
    # Encoder -> Controller feedback
    draw.line((1104, 685, 1124, 685, 1124, 595, 1227, 595, 1227, 295), fill="#9333EA", width=3)
    draw.polygon([(1227, 295), (1220, 307), (1234, 307)], fill="#9333EA")
    draw.text((1130, 565), "位置/转速反馈 θe, ωm", font=small_font, fill="#7E22CE")

    draw.text((788, 780), "说明：定子三相绕组通电产生旋转磁场，与转子永磁体相互作用", font=sub_font, fill="#334155")
    draw.text((788, 810), "产生电磁转矩，并通过编码器实现位置与速度闭环控制。", font=sub_font, fill="#334155")

    img.save(path, format="PNG")


def generate_pid_formula(path: Path) -> None:
    width, height = 1400, 850
    img = Image.new("RGB", (width, height), "#FFFFFF")
    draw = ImageDraw.Draw(img)

    title_font = _font("msyhbd.ttc", 30)
    h2_font = _font("msyhbd.ttc", 22)
    body_font = _font("msyh.ttc", 19)
    math_lg = _font("cambriai.ttf", 44)
    math_md = _font("cambriai.ttf", 32)
    math_sm = _font("cambria.ttc", 22)

    draw.rectangle((0, 0, width, 86), fill="#1E293B")
    draw.text((38, 22), "闭环电机控制：PID 控制律与传递函数", font=title_font, fill="#FFFFFF")
    draw.text((38, 60), "Proportional-Integral-Derivative (PID) Control Law & Laplace Transfer Function", font=_font("msyh.ttc", 15), fill="#CBD5E1")

    # Card 1: Error definition
    draw.rounded_rectangle((45, 116, 1355, 225), radius=12, fill="#F8FAFC", outline="#CBD5E1", width=2)
    draw.text((72, 132), "1. 跟踪误差定义 (Tracking Error)", font=h2_font, fill="#0F172A")
    draw.text((480, 152), "e(t) = r(t) - y(t)", font=math_md, fill="#1D4ED8")
    draw.text((840, 160), "r(t): 目标转速 setpoint，y(t): 实测转速 measured", font=body_font, fill="#475569")

    # Card 2: Time-domain PID formula
    draw.rounded_rectangle((45, 250, 1355, 455), radius=12, fill="#EFF6FF", outline="#2563EB", width=2)
    draw.text((72, 268), "2. 连续时间 PID 控制律 (Continuous-Time PID Control Law)", font=h2_font, fill="#1E3A8A")
    # Render clean equation layout with real integral and fraction
    eq_y = 335
    draw.text((160, eq_y), "u(t) = Kp e(t) + Ki", font=math_lg, fill="#0F172A")
    # Integral sign + limits
    draw.text((545, eq_y - 12), "∫", font=_font("cambria.ttc", 64), fill="#0F172A")
    draw.text((572, eq_y - 10), "t", font=math_sm, fill="#0F172A")
    draw.text((565, eq_y + 42), "0", font=math_sm, fill="#0F172A")
    draw.text((595, eq_y), "e(τ) dτ + Kd", font=math_lg, fill="#0F172A")
    # Fraction de(t) / dt
    draw.text((878, eq_y - 24), "de(t)", font=math_md, fill="#0F172A")
    draw.line((872, eq_y + 18, 962, eq_y + 18), fill="#0F172A", width=3)
    draw.text((898, eq_y + 24), "dt", font=math_md, fill="#0F172A")

    # Card 3: Laplace transfer function
    draw.rounded_rectangle((45, 480, 1355, 625), radius=12, fill="#F0FDF4", outline="#16A34A", width=2)
    draw.text((72, 496), "3. 拉普拉斯域传递函数 (Transfer Function)", font=h2_font, fill="#14532D")
    draw.text((220, 545), "Gc(s) =", font=math_lg, fill="#0F172A")
    draw.text((385, 526), "U(s)", font=math_md, fill="#0F172A")
    draw.line((380, 566, 458, 566), fill="#0F172A", width=3)
    draw.text((387, 572), "E(s)", font=math_md, fill="#0F172A")
    draw.text((478, 545), "= Kp +", font=math_lg, fill="#0F172A")
    draw.text((642, 526), "Ki", font=math_md, fill="#0F172A")
    draw.line((634, 566, 682, 566), fill="#0F172A", width=3)
    draw.text((650, 572), "s", font=math_md, fill="#0F172A")
    draw.text((700, 545), "+ Kd s", font=math_lg, fill="#0F172A")

    # Card 4: Parameter meanings
    draw.rounded_rectangle((45, 650, 1355, 815), radius=12, fill="#F8FAFC", outline="#CBD5E1", width=2)
    draw.text((72, 666), "参数物理意义 (Gain Parameters)", font=h2_font, fill="#0F172A")
    draw.text((72, 706), "• Kp (比例增益 Proportional Gain)：按当前误差比例输出，提高系统响应速度", font=body_font, fill="#1E293B")
    draw.text((72, 740), "• Ki (积分增益 Integral Gain)：累积历史误差 ∫ e(τ) dτ，消除系统稳态误差 (Steady-state error)", font=body_font, fill="#1E293B")
    draw.text((72, 774), "• Kd (微分增益 Derivative Gain)：响应误差变化率 de(t)/dt，抑制超调 (Overshoot) 与振荡", font=body_font, fill="#1E293B")

    img.save(path, format="PNG")


def generate_control_code(path: Path) -> None:
    width, height = 1400, 900
    img = Image.new("RGB", (width, height), "#1E1E1E")
    draw = ImageDraw.Draw(img)

    ui_font = _font("msyh.ttc", 17)
    code_font = _font("consola.ttf", 20)
    line_font = _font("consola.ttf", 18)

    # Top title bar
    draw.rectangle((0, 0, width, 46), fill="#323233")
    draw.ellipse((18, 15, 34, 31), fill="#FF5F56")
    draw.ellipse((44, 15, 60, 31), fill="#FFBD2E")
    draw.ellipse((70, 15, 86, 31), fill="#27C93F")
    draw.text((112, 11), "pid_motor_controller.py — Motor Control Loop (Python 3.13)", font=ui_font, fill="#CCCCCC")

    # Tab bar
    draw.rectangle((0, 46, width, 82), fill="#252526")
    draw.rectangle((0, 46, 280, 82), fill="#1E1E1E")
    draw.line((0, 46, 280, 46), fill="#3B82F6", width=3)
    draw.text((22, 53), "pid_motor_controller.py", font=ui_font, fill="#FFFFFF")

    lines = [
        [("from ", "#C586C0"), ("dataclasses ", "#D4D4D4"), ("import ", "#C586C0"), ("dataclass", "#4EC9B0")],
        [],
        [("@dataclass", "#DCDCAA")],
        [("class ", "#569CD6"), ("PIDGains", "#4EC9B0"), (":", "#D4D4D4")],
        [("    kp: ", "#9CDCFE"), ("float", "#4EC9B0")],
        [("    ki: ", "#9CDCFE"), ("float", "#4EC9B0")],
        [("    kd: ", "#9CDCFE"), ("float", "#4EC9B0")],
        [("    output_limit: ", "#9CDCFE"), ("float ", "#4EC9B0"), ("= ", "#D4D4D4"), ("24.0  ", "#B5CEA8"), ("# Voltage limit (V)", "#6A9955")],
        [],
        [("class ", "#569CD6"), ("PIDMotorController", "#4EC9B0"), (":", "#D4D4D4")],
        [("    ", "#D4D4D4"), ('"""Closed-loop motor speed PID controller with anti-windup."""', "#CE9178")],
        [],
        [("    def ", "#569CD6"), ("__init__", "#DCDCAA"), ("(", "#D4D4D4"), ("self", "#9CDCFE"), (", gains: ", "#D4D4D4"), ("PIDGains", "#4EC9B0"), (") -> ", "#D4D4D4"), ("None", "#569CD6"), (":", "#D4D4D4")],
        [("        self.gains = gains", "#D4D4D4")],
        [("        self.integral = ", "#D4D4D4"), ("0.0", "#B5CEA8")],
        [("        self.prev_error = ", "#D4D4D4"), ("0.0", "#B5CEA8")],
        [],
        [("    def ", "#569CD6"), ("compute", "#DCDCAA"), ("(", "#D4D4D4"), ("self", "#9CDCFE"), (", setpoint: ", "#D4D4D4"), ("float", "#4EC9B0"), (", measured: ", "#D4D4D4"), ("float", "#4EC9B0"), (", dt: ", "#D4D4D4"), ("float", "#4EC9B0"), (") -> ", "#D4D4D4"), ("float", "#4EC9B0"), (":", "#D4D4D4")],
        [("        if ", "#C586C0"), ("dt <= ", "#D4D4D4"), ("0.0", "#B5CEA8"), (":", "#D4D4D4")],
        [("            raise ", "#C586C0"), ("ValueError", "#4EC9B0"), ("(", "#D4D4D4"), ('"dt must be positive"', "#CE9178"), (")", "#D4D4D4")],
        [("        error = setpoint - measured", "#D4D4D4")],
        [("        candidate_i = self.integral + error * dt", "#D4D4D4")],
        [("        derivative = (error - self.prev_error) / dt", "#D4D4D4")],
        [("        raw = (", "#D4D4D4")],
        [("            self.gains.kp * error", "#D4D4D4")],
        [("            + self.gains.ki * candidate_i", "#D4D4D4")],
        [("            + self.gains.kd * derivative", "#D4D4D4")],
        [("        )", "#D4D4D4")],
        [("        limit = self.gains.output_limit", "#D4D4D4")],
        [("        output = ", "#D4D4D4"), ("max", "#DCDCAA"), ("(-limit, ", "#D4D4D4"), ("min", "#DCDCAA"), ("(limit, raw))", "#D4D4D4")],
        [("        # Conditional integration anti-windup", "#6A9955")],
        [("        if ", "#C586C0"), ("raw == output:", "#D4D4D4")],
        [("            self.integral = candidate_i", "#D4D4D4")],
        [("        self.prev_error = error", "#D4D4D4")],
        [("        return ", "#C586C0"), ("output", "#D4D4D4")],
    ]

    y = 98
    line_height = 22
    for idx, tokens in enumerate(lines, start=1):
        draw.text((22, y + 1), f"{idx:2d}", font=line_font, fill="#858585")
        x = 76
        for text, color in tokens:
            draw.text((x, y), text, font=code_font, fill=color)
            bbox = draw.textbbox((x, y), text, font=code_font)
            x = bbox[2]
        y += line_height

    img.save(path, format="PNG")


UTTERANCES = [
    {
        "id": "seg-1",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">同学们好，今天我们来看</voice>'
            '<voice name="Microsoft Zira Desktop"> Permanent Magnet Synchronous Motor </voice>'
            '<voice name="Microsoft Huihui Desktop">的基本结构，</voice>'
            '<voice name="Microsoft Zira Desktop">stator</voice>'
            '<voice name="Microsoft Huihui Desktop">三相绕组通入电流产生旋转磁场。</voice>'
            '</speak>'
        ),
        "ref_text": "同学们好，今天我们来看 Permanent Magnet Synchronous Motor 的基本结构，stator 三相绕组通入电流产生旋转磁场。",
        "expected_keywords": ["motor", "stator", "三相", "磁场"],
    },
    {
        "id": "seg-2",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">在定子和</voice>'
            '<voice name="Microsoft Zira Desktop">rotor</voice>'
            '<voice name="Microsoft Huihui Desktop">之间有一圈很窄的</voice>'
            '<voice name="Microsoft Zira Desktop">air gap</voice>'
            '<voice name="Microsoft Huihui Desktop">，轴尾部的</voice>'
            '<voice name="Microsoft Zira Desktop">encoder</voice>'
            '<voice name="Microsoft Huihui Desktop">负责反馈转速和转子位置。</voice>'
            '</speak>'
        ),
        "ref_text": "在定子和 rotor 之间有一圈很窄的 air gap，轴尾部的 encoder 负责反馈转速和转子位置。",
        "expected_keywords": ["rotor", "air gap", "encoder", "转速"],
    },
    {
        "id": "seg-3",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">接下来看</voice>'
            '<voice name="Microsoft Zira Desktop">PID control law</voice>'
            '<voice name="Microsoft Huihui Desktop">，比例项按当前误差输出，积分项对历史</voice>'
            '<voice name="Microsoft Zira Desktop">error</voice>'
            '<voice name="Microsoft Huihui Desktop">进行积分以消除稳态误差。</voice>'
            '</speak>'
        ),
        "ref_text": "接下来看 PID control law，比例项按当前误差输出，积分项对历史 error 进行积分以消除稳态误差。",
        "expected_keywords": ["pid", "error", "积分", "稳态误差"],
    },
    {
        "id": "seg-4",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">而微分项根据误差变化率抑制</voice>'
            '<voice name="Microsoft Zira Desktop">overshoot</voice>'
            '<voice name="Microsoft Huihui Desktop">，频域</voice>'
            '<voice name="Microsoft Zira Desktop">transfer function</voice>'
            '<voice name="Microsoft Huihui Desktop">同时包含比例、积分和微分三项。</voice>'
            '</speak>'
        ),
        "ref_text": "而微分项根据误差变化率抑制 overshoot，频域 transfer function 同时包含比例、积分和微分三项。",
        "expected_keywords": ["overshoot", "transfer function", "比例", "微分"],
    },
    {
        "id": "seg-5",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">在</voice>'
            '<voice name="Microsoft Zira Desktop">Python controller</voice>'
            '<voice name="Microsoft Huihui Desktop">代码里，</voice>'
            '<voice name="Microsoft Zira Desktop">compute</voice>'
            '<voice name="Microsoft Huihui Desktop">函数先计算</voice>'
            '<voice name="Microsoft Zira Desktop">setpoint</voice>'
            '<voice name="Microsoft Huihui Desktop">与实测值的差，再限制输出电压范围。</voice>'
            '</speak>'
        ),
        "ref_text": "在 Python controller 代码里，compute 函数先计算 setpoint 与实测值的差，再限制输出电压范围。",
        "expected_keywords": ["python", "controller", "compute", "setpoint"],
    },
    {
        "id": "seg-6",
        "ssml": (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            '<voice name="Microsoft Huihui Desktop">当输出发生饱和时，我们通过</voice>'
            '<voice name="Microsoft Zira Desktop">conditional integration</voice>'
            '<voice name="Microsoft Huihui Desktop">实现</voice>'
            '<voice name="Microsoft Zira Desktop">anti-windup</voice>'
            '<voice name="Microsoft Huihui Desktop">，防止积分项继续累积。</voice>'
            '</speak>'
        ),
        "ref_text": "当输出发生饱和时，我们通过 conditional integration 实现 anti-windup，防止积分项继续累积。",
        "expected_keywords": ["conditional", "anti", "积分"],
    },
]


def _resample_wav_16k_mono(src: Path) -> bytes:
    with wave.open(str(src), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM from SpeechSynthesizer, got {sampwidth * 8}-bit")
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    if channels > 1:
        samples = [sum(samples[i : i + channels]) // channels for i in range(0, len(samples), channels)]
    if framerate != 16000:
        ratio = framerate / 16000.0
        target_len = int(len(samples) / ratio)
        resampled = []
        for idx in range(target_len):
            pos = idx * ratio
            left = int(pos)
            frac = pos - left
            right = min(left + 1, len(samples) - 1)
            val = int(samples[left] * (1.0 - frac) + samples[right] * frac)
            resampled.append(max(-32768, min(32767, val)))
        samples = resampled
    return struct.pack(f"<{len(samples)}h", *samples)


def synthesize_bilingual_audio(wav_path: Path, ref_path: Path) -> dict:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    silence_ms = 900
    silence_bytes = b"\x00\x00" * (16000 * silence_ms // 1000)

    segments_meta = []
    pcm_chunks = [silence_bytes]
    cursor_ms = silence_ms

    with tempfile.TemporaryDirectory(prefix="mla-tts-") as tmp:
        tmp_dir = Path(tmp)
        ps_lines = [
            "Add-Type -AssemblyName System.Speech",
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
            "$s.Rate = 0",
        ]
        for idx, item in enumerate(UTTERANCES):
            out_wav = tmp_dir / f"utt_{idx}.wav"
            ssml_escaped = item["ssml"].replace("'", "''")
            ps_lines.append(f"$s.SetOutputToWaveFile('{out_wav}')")
            ps_lines.append(f"$s.SpeakSsml('{ssml_escaped}')")
        ps_lines.append("$s.Dispose()")
        script_file = tmp_dir / "synth.ps1"
        script_file.write_text("\n".join(ps_lines), encoding="utf-8-sig")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )
        _ = proc

        for idx, item in enumerate(UTTERANCES):
            pcm = _resample_wav_16k_mono(tmp_dir / f"utt_{idx}.wav")
            # Trim leading/trailing near-silence (< 150) for accurate speech interval ground truth
            vals = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            first = next((i for i, v in enumerate(vals) if abs(v) > 150), 0)
            last = next((i for i in range(len(vals) - 1, -1, -1) if abs(vals[i]) > 150), len(vals) - 1)
            dur_ms = (len(pcm) // 2) * 1000 // 16000
            speech_start = cursor_ms + first * 1000 // 16000
            speech_end = cursor_ms + (last + 1) * 1000 // 16000
            segments_meta.append({
                "id": item["id"],
                "start_ms": speech_start,
                "end_ms": speech_end,
                "ref_text": item["ref_text"],
                "expected_keywords": item["expected_keywords"],
            })
            pcm_chunks.append(pcm)
            pcm_chunks.append(silence_bytes)
            cursor_ms += dur_ms + silence_ms

    all_pcm = b"".join(pcm_chunks)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(all_pcm)

    # Align capture timestamps around the 3 topics
    captures = [
        {
            "key": "motor",
            "image": "motor_structure.png",
            "expected_kind": "diagram",
            "at_ms": segments_meta[1]["start_ms"] + 500,
            "before_ms": 15000,
            "after_ms": 5000,
        },
        {
            "key": "pid",
            "image": "pid_formula.png",
            "expected_kind": "formula",
            "at_ms": segments_meta[3]["start_ms"] + 500,
            "before_ms": 10000,
            "after_ms": 5000,
        },
        {
            "key": "code",
            "image": "control_code.png",
            "expected_kind": "code",
            "at_ms": segments_meta[5]["start_ms"] + 500,
            "before_ms": 10000,
            "after_ms": 5000,
        },
    ]

    ref_data = {
        "title": "永磁同步电机结构与 PID 闭环控制（阶段 1 QA 实测）",
        "sample_rate": 16000,
        "total_duration_ms": cursor_ms,
        "segments": segments_meta,
        "captures": captures,
    }
    ref_path.write_text(json.dumps(ref_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return ref_data


def main() -> None:
    generate_motor_diagram(SAMPLES_DIR / "motor_structure.png")
    generate_pid_formula(SAMPLES_DIR / "pid_formula.png")
    generate_control_code(SAMPLES_DIR / "control_code.png")
    ref = synthesize_bilingual_audio(SAMPLES_DIR / "lecture_bilingual.wav", SAMPLES_DIR / "transcript_ref.json")
    print(f"Generated 3 PNG samples, transcript_ref.json, and lecture_bilingual.wav ({ref['total_duration_ms']} ms)")


if __name__ == "__main__":
    main()
