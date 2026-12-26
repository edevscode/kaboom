"""Generate matching multi-resolution Windows icons for the KABOOM utility suite.

Produces:
- assets/rest_well.ico  (dark badge, glowing crimson-red power/shutdown symbol)
- assets/wake_up.ico    (dark badge, glowing emerald-green power/restore symbol)
- assets/restart.ico    (dark badge, glowing cyan-blue circular restart arrow)
- assets/kaboom.ico     (dark badge, shared crimson + emerald KABOOM suite emblem)
"""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter


ICON_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _draw_base_tile(
    size: int,
    border_rgba: tuple[int, int, int, int],
    glow_rgba: tuple[int, int, int, int],
) -> Image.Image:
    """Render the shared dark rounded tile with subtle radial glow and accent rim."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pad = int(size * 0.05)
    radius = int(size * 0.22)

    # Base dark slate tile
    base = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(base)
    d.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(18, 21, 28, 255),
    )

    # Soft interior radial glow clipped to rounded tile
    glow_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    cx, cy = size / 2.0, size / 2.0
    gr = size * 0.34
    gd.ellipse([cx - gr, cy - gr, cx + gr, cy + gr], fill=glow_rgba)
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=size * 0.11))

    mask = Image.new("L", (size, size), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=255)
    base.paste(glow_layer, (0, 0), mask)

    img = Image.alpha_composite(img, base)

    # Crisp accent rim + subtle inner highlight
    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    rim_w = max(3, int(size * 0.032))
    rd.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        outline=border_rgba,
        width=rim_w,
    )
    inner_pad = pad + rim_w + int(size * 0.012)
    rd.rounded_rectangle(
        [inner_pad, inner_pad, size - inner_pad, size - inner_pad],
        radius=max(4, radius - rim_w),
        outline=(255, 255, 255, 22),
        width=max(1, int(size * 0.008)),
    )
    return Image.alpha_composite(img, rim)


def _draw_power_ring(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    ring_r: float,
    stroke: int,
    color: tuple[int, int, int, int],
    start_deg: float = -50.0,
    end_deg: float = 230.0,
) -> None:
    """Draw a smooth open power ring with rounded endcaps."""
    bbox = [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r]
    draw.arc(bbox, start=start_deg, end=end_deg, fill=color, width=stroke)

    cap_r = stroke / 2.0
    mid_r = ring_r - stroke / 2.0
    for angle_deg in (start_deg, end_deg):
        rad = math.radians(angle_deg)
        ex = cx + mid_r * math.cos(rad)
        ey = cy + mid_r * math.sin(rad)
        draw.ellipse([ex - cap_r, ey - cap_r, ex + cap_r, ey + cap_r], fill=color)


def _add_symbol_glow(
    base: Image.Image,
    symbol_layer: Image.Image,
    blur_radius: float,
) -> Image.Image:
    """Composite a soft luminous halo directly behind the crisp foreground glyph."""
    halo = symbol_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    out = Image.alpha_composite(base, halo)
    return Image.alpha_composite(out, symbol_layer)


def render_rest_well(size: int = 512) -> Image.Image:
    """Dark tile + glowing crimson-red power/shutdown icon."""
    base = _draw_base_tile(
        size,
        border_rgba=(235, 58, 52, 255),
        glow_rgba=(220, 38, 38, 115),
    )

    sym = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sym)

    cx = size / 2.0
    cy = size * 0.53
    ring_r = size * 0.275
    stroke = max(6, int(size * 0.078))

    _draw_power_ring(draw, cx, cy, ring_r, stroke, (255, 68, 58, 255))

    # Crisp vertical power stem
    stem_half_w = stroke / 2.0
    stem_top = cy - ring_r * 1.18
    stem_bottom = cy - ring_r * 0.08
    draw.rounded_rectangle(
        [cx - stem_half_w, stem_top, cx + stem_half_w, stem_bottom],
        radius=stem_half_w,
        fill=(255, 178, 130, 255),
    )

    return _add_symbol_glow(base, sym, blur_radius=size * 0.045)


def render_wake_up(size: int = 512) -> Image.Image:
    """Dark tile + glowing emerald-green power/restore icon (matching sibling to Rest Well)."""
    base = _draw_base_tile(
        size,
        border_rgba=(34, 214, 118, 255),
        glow_rgba=(16, 185, 100, 115),
    )

    sym = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sym)

    cx = size / 2.0
    cy = size * 0.54
    ring_r = size * 0.275
    stroke = max(6, int(size * 0.078))

    # Matching emerald-green power ring (slightly wider top opening for restore arrow stem)
    _draw_power_ring(draw, cx, cy, ring_r, stroke, (46, 232, 132, 255), start_deg=-44.0, end_deg=224.0)

    # Upward power-restore stem + crisp chevron arrowhead signifying Wake Up / Restore
    stem_half_w = stroke * 0.44
    tip_y = cy - ring_r * 1.24
    head_base_y = cy - ring_r * 0.72
    stem_bottom = cy + ring_r * 0.05
    arrow_half_w = ring_r * 0.44

    # Vertical stem
    draw.rounded_rectangle(
        [cx - stem_half_w, head_base_y - stroke * 0.15, cx + stem_half_w, stem_bottom],
        radius=stem_half_w,
        fill=(164, 255, 206, 255),
    )
    # Crisp upward arrow head
    draw.polygon(
        [
            (cx, tip_y),
            (cx - arrow_half_w, head_base_y),
            (cx + arrow_half_w, head_base_y),
        ],
        fill=(164, 255, 206, 255),
    )

    return _add_symbol_glow(base, sym, blur_radius=size * 0.045)


def render_restart(size: int = 512) -> Image.Image:
    """Dark tile + glowing cyan-blue circular restart arrow (unmistakable from Red/Green)."""
    base = _draw_base_tile(
        size,
        border_rgba=(36, 182, 255, 255),
        glow_rgba=(14, 150, 235, 118),
    )

    sym = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sym)

    cx = size / 2.0
    cy = size * 0.52
    ring_r = size * 0.275
    stroke = max(6, int(size * 0.078))

    # Smooth open circular arrow arc (leaving clean top-right gap for arrowhead)
    start_deg = 22.0
    end_deg = 308.0
    _draw_power_ring(draw, cx, cy, ring_r, stroke, (56, 208, 255, 255), start_deg=start_deg, end_deg=end_deg)

    # Crisp clockwise arrowhead anchored at end_deg (~308 deg, pointing down-right along tangent)
    mid_r = ring_r - stroke / 2.0
    rad = math.radians(end_deg)
    ax = cx + mid_r * math.cos(rad)
    ay = cy + mid_r * math.sin(rad)
    # Clockwise tangent at angle `rad` in screen coordinates (y down): (-sin(rad), cos(rad))
    tx, ty = -math.sin(rad), math.cos(rad)
    # Outward radial unit vector: (cos(rad), sin(rad))
    rx, ry = math.cos(rad), math.sin(rad)

    head_len = size * 0.145
    head_wing = size * 0.095
    tip = (ax + tx * head_len, ay + ty * head_len)
    wing_outer = (ax - tx * (head_len * 0.28) + rx * head_wing, ay - ty * (head_len * 0.28) + ry * head_wing)
    wing_inner = (ax - tx * (head_len * 0.28) - rx * head_wing, ay - ty * (head_len * 0.28) - ry * head_wing)
    draw.polygon([tip, wing_outer, wing_inner], fill=(176, 240, 255, 255))

    return _add_symbol_glow(base, sym, blur_radius=size * 0.045)


def render_shared_kaboom(size: int = 512) -> Image.Image:
    """Shared KABOOM brand tile combining crimson and emerald suite accents."""
    base = _draw_base_tile(
        size,
        border_rgba=(180, 192, 210, 220),
        glow_rgba=(120, 140, 220, 80),
    )

    sym = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sym)

    cx = size / 2.0
    cy = size * 0.53
    ring_r = size * 0.275
    stroke = max(6, int(size * 0.078))

    # Left half crimson (Rest Well), right half emerald (Wake Up)
    _draw_power_ring(draw, cx, cy, ring_r, stroke, (255, 72, 62, 255), start_deg=96.0, end_deg=228.0)
    _draw_power_ring(draw, cx, cy, ring_r, stroke, (46, 232, 132, 255), start_deg=-48.0, end_deg=84.0)

    stem_half_w = stroke / 2.0
    stem_top = cy - ring_r * 1.18
    stem_bottom = cy - ring_r * 0.08
    draw.rounded_rectangle(
        [cx - stem_half_w, stem_top, cx + stem_half_w, stem_bottom],
        radius=stem_half_w,
        fill=(240, 246, 255, 255),
    )

    return _add_symbol_glow(base, sym, blur_radius=size * 0.04)


def save_multires_ico(img: Image.Image, out_path: Path) -> None:
    """Save a high-res RGBA image as a multi-resolution Windows .ico file."""
    img.save(out_path, format="ICO", sizes=ICON_SIZES)
    with Image.open(out_path) as check:
        embedded = sorted(check.info.get("sizes", set()))
    print(f"Generated {out_path.name}: {out_path.stat().st_size} bytes | sizes={embedded}")


def main() -> None:
    assets_dir = Path(__file__).resolve().parent
    save_multires_ico(render_rest_well(512), assets_dir / "rest_well.ico")
    save_multires_ico(render_wake_up(512), assets_dir / "wake_up.ico")
    save_multires_ico(render_restart(512), assets_dir / "restart.ico")
    save_multires_ico(render_shared_kaboom(512), assets_dir / "kaboom.ico")


if __name__ == "__main__":
    main()
