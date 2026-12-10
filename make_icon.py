"""Draws the app icon (app_icon.icns). Run during the build; needs Pillow."""
from PIL import Image, ImageDraw, ImageFilter

S, M = 1024, 100


def main():
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    top, bot = (255, 176, 59), (240, 98, 22)   # orange gradient
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)) + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([M, M, S - M, S - M], radius=185, fill=255)

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle([M, M + 18, S - M, S - M + 18], radius=185, fill=(0, 0, 0, 90))
    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(18)))
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    cx, cy = 480, 470  # play triangle, optically centred
    d.polygon([(cx - 120, cy - 165), (cx - 120, cy + 165), (cx + 170, cy)], fill="white")

    bx, by, r = 690, 690, 150  # download badge
    badge = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(badge).ellipse([bx - r + 6, by - r + 14, bx + r + 6, by + r + 14], fill=(0, 0, 0, 70))
    img = Image.alpha_composite(img, badge.filter(ImageFilter.GaussianBlur(10)))
    d = ImageDraw.Draw(img)
    d.ellipse([bx - r, by - r, bx + r, by + r], fill="white")
    orange = (234, 106, 20)
    d.rounded_rectangle([bx - 22, by - 90, bx + 22, by + 20], radius=10, fill=orange)
    d.polygon([(bx - 70, by + 5), (bx + 70, by + 5), (bx, by + 80)], fill=orange)

    img.save("app_icon.icns", sizes=[(16, 16), (32, 32), (64, 64), (128, 128),
                                     (256, 256), (512, 512), (1024, 1024)])
    print("app_icon.icns written")


if __name__ == "__main__":
    main()
