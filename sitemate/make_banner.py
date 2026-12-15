from PIL import Image, ImageDraw, ImageFont, ImageFilter
import os

W, H = 1200, 630
NAVY = (15, 27, 46)
GOLD = (247, 189, 75)
WHITE = (255, 255, 255)
GREY = (176, 189, 206)

FONT = "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf"

# --- background: soft vertical gradient + subtle radial glow behind icon ---
base = Image.new("RGB", (W, H), NAVY)
top = (13, 23, 40)
bot = (18, 33, 55)
grad = Image.new("RGB", (1, H))
gd = ImageDraw.Draw(grad)
for y in range(H):
    t = y / (H - 1)
    gd.point((0, y), tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
grad = grad.resize((W, H))
base.paste(grad, (0, 0))

glow = Image.new("L", (W, H), 0)
gdr = ImageDraw.Draw(glow)
gdr.ellipse([60, 90, 620, 650], fill=70)
glow = glow.filter(ImageFilter.GaussianBlur(110))
base.paste(Image.new("RGB", (W, H), (36, 58, 92)), (0, 0), glow)
img = base.convert("RGBA")

# --- icon on the left ---
icon = Image.open("downloads/sitemate_app_icon.png").convert("RGBA")
ICON = 400
icon = icon.resize((ICON, ICON), Image.LANCZOS)
# rounded mask for clean edges
mask = Image.new("L", (ICON, ICON), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, ICON - 1, ICON - 1], radius=int(ICON * 0.22), fill=255)
icon.putalpha(Image.composite(icon.getchannel("A"), Image.new("L", (ICON, ICON), 0), mask))
ix, iy = 70, (H - ICON) // 2

# soft shadow behind icon
shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
ImageDraw.Draw(shadow).rounded_rectangle(
    [ix - 8, iy + 10, ix + ICON + 8, iy + ICON + 26], radius=int(ICON * 0.22), fill=(0, 0, 0, 120)
)
shadow = shadow.filter(ImageFilter.GaussianBlur(26))
img = Image.alpha_composite(img, shadow)
img.alpha_composite(icon, (ix, iy))

d = ImageDraw.Draw(img)

# --- text block on the right ---
def fit(text, size, maxw, stroke=0):
    while size > 10:
        f = ImageFont.truetype(FONT, size)
        w = d.textlength(text, font=f)
        if w + stroke * 2 <= maxw:
            return f, size, w
        size -= 1
    f = ImageFont.truetype(FONT, 10)
    return f, 10, d.textlength(text, font=f)

TX = ix + ICON + 62          # text left edge
MAXW = W - TX - 58           # available width

LABEL = "(주)에스비테크 · 청주 현장"
TITLE = "공도구 및 자재 현황"
SUB   = "실시간 재고 · 불출 · 반납 현황판"
PILL  = "보기 전용 · 실시간 동기화"

f1, s1, w1 = fit(LABEL, 40, MAXW)
f2, s2, w2 = fit(TITLE, 74, MAXW, stroke=2)
f3, s3, w3 = fit(SUB, 36, MAXW)
f4, s4, w4 = fit(PILL, 25, MAXW - 80)

GAP_RULE_LABEL = 15
GAP_LABEL_TITLE = 22
GAP_TITLE_SUB = 24
GAP_SUB_PILL = 30
RULE_H = 6
PAD_X, PAD_Y = 20, 10

pill_w = w4 + PAD_X * 2
pill_h = s4 + PAD_Y * 2 + 6

block_h = RULE_H + GAP_RULE_LABEL + s1 + GAP_LABEL_TITLE + s2 + GAP_TITLE_SUB + s3 + GAP_SUB_PILL + pill_h
y = (H - block_h) // 2 - 2

# small gold rule above the label (echoes the icon artwork)
d.rounded_rectangle([TX, y, TX + 56, y + RULE_H], radius=3, fill=GOLD)
y += RULE_H + GAP_RULE_LABEL

d.text((TX, y), LABEL, font=f1, fill=GOLD)
y += s1 + GAP_LABEL_TITLE

d.text((TX, y), TITLE, font=f2, fill=WHITE, stroke_width=2, stroke_fill=WHITE)
y += s2 + GAP_TITLE_SUB

d.text((TX, y), SUB, font=f3, fill=GREY)
y += s3 + GAP_SUB_PILL

# "보기 전용" pill drawn on its own layer so the alpha actually blends
ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
od = ImageDraw.Draw(ov)
box = [TX, y, TX + pill_w, y + pill_h]
od.rounded_rectangle(box, radius=pill_h // 2, fill=(247, 189, 75, 34), outline=(247, 189, 75, 130), width=2)
od.text((TX + PAD_X, y + PAD_Y), PILL, font=f4, fill=(247, 205, 128, 255))
img = Image.alpha_composite(img, ov)
d = ImageDraw.Draw(img)

img.convert("RGB").save("projects/sitemate-share/og-banner.png", "PNG", optimize=True)
print("saved", img.size, "block_h", block_h)
