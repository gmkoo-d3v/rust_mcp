use crate::config::{ErrorCode, McpError};
use base64::Engine as _;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs::File;
use std::io::BufWriter;
use std::path::Path;

/// Maximum canvas area accepted by post-processing rasterizers (4096x4096 RGBA = 64 MiB).
pub const MAX_CANVAS_PIXELS: u64 = 16_777_216;

fn ensure_png_destination(out_path: &Path) -> Result<(), McpError> {
    let is_png = out_path
        .extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("png"));
    if !is_png {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!(
                "PNG output path '{}' must end with .png",
                out_path.display()
            ),
        ));
    }
    Ok(())
}

pub(crate) fn checked_canvas_len(width: u32, height: u32) -> Result<usize, McpError> {
    let pixels = (width as u64)
        .checked_mul(height as u64)
        .ok_or_else(|| {
            McpError::new(
                ErrorCode::InvalidParams,
                format!("Canvas {}x{} pixel count overflows", width, height),
            )
        })?;
    if pixels == 0 || pixels > MAX_CANVAS_PIXELS {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!(
                "Canvas {}x{} exceeds maximum allowed pixel count {}",
                width, height, MAX_CANVAS_PIXELS
            ),
        ));
    }
    let bytes = pixels.checked_mul(4).ok_or_else(|| {
        McpError::new(
            ErrorCode::InvalidParams,
            format!("Canvas {}x{} RGBA byte size overflows", width, height),
        )
    })?;
    usize::try_from(bytes).map_err(|_| {
        McpError::new(
            ErrorCode::InvalidParams,
            format!("Canvas {}x{} RGBA byte size exceeds address space", width, height),
        )
    })
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ProjectedJoint {
    #[serde(default)]
    pub index: Option<usize>,
    pub name: String,
    pub u: f32,
    pub v: f32,
    #[serde(default)]
    pub occluded: bool,
    #[serde(default = "default_true")]
    pub in_frame: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct OpenPosePerson {
    pub armature: String,
    pub joints: Vec<ProjectedJoint>,
}

struct Rgba8Image {
    width: u32,
    height: u32,
    pixels: Vec<u8>,
}

fn load_png_as_rgba8(path: &Path) -> Result<Rgba8Image, McpError> {
    let file = File::open(path).map_err(|e| {
        McpError::new(
            ErrorCode::IoError,
            format!("Failed to open PNG '{}': {}", path.display(), e),
        )
    })?;
    let mut dec = png::Decoder::new(std::io::BufReader::new(file));
    dec.set_transformations(png::Transformations::EXPAND);
    let mut reader = dec.read_info().map_err(|e| {
        McpError::new(
            ErrorCode::IoError,
            format!("Failed to read PNG header '{}': {}", path.display(), e),
        )
    })?;
    let _ = checked_canvas_len(reader.info().width, reader.info().height)?;
    let mut buf = vec![0u8; reader.output_buffer_size()];
    let info = reader.next_frame(&mut buf).map_err(|e| {
        McpError::new(
            ErrorCode::IoError,
            format!("Failed to decode PNG frame '{}': {}", path.display(), e),
        )
    })?;
    let raw = &buf[..info.buffer_size()];
    let pixel_count = (info.width as u64)
        .checked_mul(info.height as u64)
        .filter(|p| *p > 0 && *p <= MAX_CANVAS_PIXELS)
        .and_then(|p| usize::try_from(p).ok())
        .ok_or_else(|| {
            McpError::new(
                ErrorCode::InvalidParams,
                format!("PNG {}x{} exceeds maximum allowed pixel count", info.width, info.height),
            )
        })?;
    let mut rgba = Vec::with_capacity(pixel_count * 4);

    match (info.bit_depth, info.color_type) {
        (png::BitDepth::Eight, png::ColorType::Rgba) => {
            rgba.extend_from_slice(raw);
        }
        (png::BitDepth::Eight, png::ColorType::Rgb) => {
            for px in raw.as_chunks::<3>().0 {
                rgba.extend_from_slice(&[px[0], px[1], px[2], 255]);
            }
        }
        (png::BitDepth::Eight, png::ColorType::GrayscaleAlpha) => {
            for px in raw.as_chunks::<2>().0 {
                rgba.extend_from_slice(&[px[0], px[0], px[0], px[1]]);
            }
        }
        (png::BitDepth::Eight, png::ColorType::Grayscale) => {
            for &g in raw {
                rgba.extend_from_slice(&[g, g, g, 255]);
            }
        }
        (png::BitDepth::Sixteen, png::ColorType::Rgba) => {
            for px in raw.as_chunks::<8>().0 {
                rgba.extend_from_slice(&[px[0], px[2], px[4], px[6]]);
            }
        }
        (png::BitDepth::Sixteen, png::ColorType::Rgb) => {
            for px in raw.as_chunks::<6>().0 {
                rgba.extend_from_slice(&[px[0], px[2], px[4], 255]);
            }
        }
        (png::BitDepth::Sixteen, png::ColorType::GrayscaleAlpha) => {
            for px in raw.as_chunks::<4>().0 {
                rgba.extend_from_slice(&[px[0], px[0], px[0], px[2]]);
            }
        }
        (png::BitDepth::Sixteen, png::ColorType::Grayscale) => {
            for px in raw.as_chunks::<2>().0 {
                let g = px[0];
                rgba.extend_from_slice(&[g, g, g, 255]);
            }
        }
        (d, c) => {
            return Err(McpError::new(
                ErrorCode::Unsupported,
                format!("Unsupported PNG format depth={:?} color={:?}", d, c),
            ));
        }
    }

    Ok(Rgba8Image {
        width: info.width,
        height: info.height,
        pixels: rgba,
    })
}

fn write_rgba8_to<W: std::io::Write>(img: &Rgba8Image, writer: W) -> Result<(), McpError> {
    let mut enc = png::Encoder::new(writer, img.width, img.height);
    enc.set_color(png::ColorType::Rgba);
    enc.set_depth(png::BitDepth::Eight);
    let mut png_writer = enc
        .write_header()
        .map_err(|e| McpError::new(ErrorCode::IoError, format!("PNG header encode: {}", e)))?;
    png_writer
        .write_image_data(&img.pixels)
        .map_err(|e| McpError::new(ErrorCode::IoError, format!("PNG data encode: {}", e)))?;
    Ok(())
}

fn encode_rgba8_png(img: &Rgba8Image) -> Result<Vec<u8>, McpError> {
    let mut out = Vec::new();
    write_rgba8_to(img, &mut out)?;
    Ok(out)
}

fn write_rgba8_png(img: &Rgba8Image, out_path: &Path) -> Result<(), McpError> {
    ensure_png_destination(out_path)?;
    if let Some(parent) = out_path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| {
            McpError::new(
                ErrorCode::IoError,
                format!("Failed creating parent dir '{}': {}", parent.display(), e),
            )
        })?;
    }
    let file = File::create(out_path).map_err(|e| {
        McpError::new(
            ErrorCode::IoError,
            format!("Failed creating PNG '{}': {}", out_path.display(), e),
        )
    })?;
    write_rgba8_to(img, BufWriter::new(file))
}

fn blit_tile(
    canvas: &mut [u8],
    total_w: u32,
    src_raw: &Rgba8Image,
    tile_w: u32,
    tile_h: u32,
    ox: u32,
    oy: u32,
) {
    let resized;
    let pixels: &[u8] = if src_raw.width != tile_w || src_raw.height != tile_h {
        resized = resize_bilinear(src_raw, tile_w, tile_h);
        &resized.pixels
    } else {
        &src_raw.pixels
    };
    let row_bytes = (tile_w * 4) as usize;
    for y in 0..tile_h {
        let src_row_start = (y * tile_w * 4) as usize;
        let dst_row_start = (((oy + y) * total_w + ox) * 4) as usize;
        canvas[dst_row_start..dst_row_start + row_bytes]
            .copy_from_slice(&pixels[src_row_start..src_row_start + row_bytes]);
    }
}

fn resize_bilinear(src: &Rgba8Image, dst_w: u32, dst_h: u32) -> Rgba8Image {
    if src.width == dst_w && src.height == dst_h {
        return Rgba8Image {
            width: src.width,
            height: src.height,
            pixels: src.pixels.clone(),
        };
    }
    let dst_len = (dst_w as u64)
        .checked_mul(dst_h as u64)
        .and_then(|p| p.checked_mul(4))
        .and_then(|b| usize::try_from(b).ok())
        .expect("resize dimensions derived from validated canvas");
    let mut dst = vec![0u8; dst_len];
    let sw = src.width as f32;
    let sh = src.height as f32;
    let dw = dst_w.max(1) as f32;
    let dh = dst_h.max(1) as f32;

    for y in 0..dst_h {
        let sy = ((y as f32 + 0.5) * sh / dh - 0.5).clamp(0.0, (src.height - 1) as f32);
        let y0 = sy.floor() as u32;
        let y1 = (y0 + 1).min(src.height - 1);
        let fy = sy - y0 as f32;

        for x in 0..dst_w {
            let sx = ((x as f32 + 0.5) * sw / dw - 0.5).clamp(0.0, (src.width - 1) as f32);
            let x0 = sx.floor() as u32;
            let x1 = (x0 + 1).min(src.width - 1);
            let fx = sx - x0 as f32;

            let i00 = ((y0 as u64 * src.width as u64 + x0 as u64) * 4) as usize;
            let i10 = ((y0 as u64 * src.width as u64 + x1 as u64) * 4) as usize;
            let i01 = ((y1 as u64 * src.width as u64 + x0 as u64) * 4) as usize;
            let i11 = ((y1 as u64 * src.width as u64 + x1 as u64) * 4) as usize;

            let out_i = ((y as u64 * dst_w as u64 + x as u64) * 4) as usize;
            for c in 0..4 {
                let top = src.pixels[i00 + c] as f32 * (1.0 - fx) + src.pixels[i10 + c] as f32 * fx;
                let bot = src.pixels[i01 + c] as f32 * (1.0 - fx) + src.pixels[i11 + c] as f32 * fx;
                dst[out_i + c] = (top * (1.0 - fy) + bot * fy).round().clamp(0.0, 255.0) as u8;
            }
        }
    }

    Rgba8Image {
        width: dst_w,
        height: dst_h,
        pixels: dst,
    }
}

pub fn make_preview_png_base64(path: &Path, max_side: u32) -> Result<String, McpError> {
    let img = load_png_as_rgba8(path)?;
    let max_dim = img.width.max(img.height);
    let preview = if max_dim > max_side && max_side > 0 {
        let scale = max_side as f32 / max_dim as f32;
        let nw = ((img.width as f32 * scale).round() as u32).max(1);
        let nh = ((img.height as f32 * scale).round() as u32).max(1);
        resize_bilinear(&img, nw, nh)
    } else {
        img
    };
    let png_bytes = encode_rgba8_png(&preview)?;
    Ok(base64::engine::general_purpose::STANDARD.encode(png_bytes))
}

pub fn stitch_quad_view(paths: [&Path; 4], out_path: &Path) -> Result<(u32, u32), McpError> {
    ensure_png_destination(out_path)?;
    let imgs = [
        load_png_as_rgba8(paths[0])?,
        load_png_as_rgba8(paths[1])?,
        load_png_as_rgba8(paths[2])?,
        load_png_as_rgba8(paths[3])?,
    ];
    let tile_w = imgs[0].width.max(1);
    let tile_h = imgs[0].height.max(1);
    let total_w = tile_w.checked_mul(2).ok_or_else(|| {
        McpError::new(ErrorCode::InvalidParams, "Quad view canvas width overflows")
    })?;
    let total_h = tile_h.checked_mul(2).ok_or_else(|| {
        McpError::new(ErrorCode::InvalidParams, "Quad view canvas height overflows")
    })?;
    let canvas_len = checked_canvas_len(total_w, total_h)?;
    let mut canvas = vec![0u8; canvas_len];

    let offsets = [(0u32, 0u32), (tile_w, 0), (0, tile_h), (tile_w, tile_h)];
    for (idx, src_raw) in imgs.iter().enumerate() {
        let (ox, oy) = offsets[idx];
        blit_tile(&mut canvas, total_w, src_raw, tile_w, tile_h, ox, oy);
    }

    // 2px center grid divider
    for y in 0..total_h {
        for dx in [tile_w.saturating_sub(1), tile_w.min(total_w - 1)] {
            let i = ((y * total_w + dx) * 4) as usize;
            canvas[i..i + 4].copy_from_slice(&[24, 24, 24, 255]);
        }
    }
    for x in 0..total_w {
        for dy in [tile_h.saturating_sub(1), tile_h.min(total_h - 1)] {
            let i = ((dy * total_w + x) * 4) as usize;
            canvas[i..i + 4].copy_from_slice(&[24, 24, 24, 255]);
        }
    }

    write_rgba8_png(
        &Rgba8Image {
            width: total_w,
            height: total_h,
            pixels: canvas,
        },
        out_path,
    )?;
    Ok((total_w, total_h))
}

pub fn stitch_storyboard(
    paths: &[&Path],
    columns: u32,
    out_path: &Path,
) -> Result<(u32, u32), McpError> {
    ensure_png_destination(out_path)?;
    if paths.is_empty() {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            "stitch_storyboard requires at least one PNG tile",
        ));
    }
    let mut imgs = Vec::with_capacity(paths.len());
    for p in paths {
        imgs.push(load_png_as_rgba8(p)?);
    }
    let tile_w = imgs[0].width.max(1);
    let tile_h = imgs[0].height.max(1);
    let cols = columns.max(1).min(imgs.len() as u32);
    let rows_u64 = (imgs.len() as u64).div_ceil(cols as u64);
    let rows = u32::try_from(rows_u64).map_err(|_| {
        McpError::new(ErrorCode::InvalidParams, "Storyboard row count overflows")
    })?;
    let total_w = tile_w.checked_mul(cols).ok_or_else(|| {
        McpError::new(ErrorCode::InvalidParams, "Storyboard canvas width overflows")
    })?;
    let total_h = tile_h.checked_mul(rows).ok_or_else(|| {
        McpError::new(ErrorCode::InvalidParams, "Storyboard canvas height overflows")
    })?;
    let canvas_len = checked_canvas_len(total_w, total_h)?;
    let mut canvas = vec![0u8; canvas_len];
    for px in canvas.as_chunks_mut::<4>().0 {
        *px = [20, 20, 20, 255];
    }

    for (idx, src_raw) in imgs.iter().enumerate() {
        let col_idx = (idx as u32) % cols;
        let row_idx = (idx as u32) / cols;
        let ox = col_idx * tile_w;
        let oy = row_idx * tile_h;
        blit_tile(&mut canvas, total_w, src_raw, tile_w, tile_h, ox, oy);
    }

    for c in 1..cols {
        let x = c * tile_w;
        for y in 0..total_h {
            let i = ((y * total_w + x) * 4) as usize;
            canvas[i..i + 4].copy_from_slice(&[12, 12, 12, 255]);
        }
    }
    for r in 1..rows {
        let y = r * tile_h;
        for x in 0..total_w {
            let i = ((y * total_w + x) * 4) as usize;
            canvas[i..i + 4].copy_from_slice(&[12, 12, 12, 255]);
        }
    }

    write_rgba8_png(
        &Rgba8Image {
            width: total_w,
            height: total_h,
            pixels: canvas,
        },
        out_path,
    )?;
    Ok((total_w, total_h))
}

const COCO18_LIMBS: &[(usize, usize, [u8; 3])] = &[
    (1, 2, [255, 0, 0]),
    (1, 5, [255, 85, 0]),
    (2, 3, [255, 170, 0]),
    (3, 4, [255, 255, 0]),
    (5, 6, [170, 255, 0]),
    (6, 7, [85, 255, 0]),
    (1, 8, [0, 255, 0]),
    (8, 9, [0, 255, 85]),
    (9, 10, [0, 255, 170]),
    (1, 11, [0, 255, 255]),
    (11, 12, [0, 170, 255]),
    (12, 13, [0, 85, 255]),
    (1, 0, [0, 0, 255]),
    (0, 14, [85, 0, 255]),
    (14, 16, [170, 0, 255]),
    (0, 15, [255, 0, 255]),
    (15, 17, [255, 0, 170]),
];

const BODY25_LIMBS: &[(usize, usize, [u8; 3])] = &[
    (1, 8, [255, 0, 85]),
    (1, 2, [255, 0, 0]),
    (1, 5, [255, 85, 0]),
    (2, 3, [255, 170, 0]),
    (3, 4, [255, 255, 0]),
    (5, 6, [170, 255, 0]),
    (6, 7, [85, 255, 0]),
    (8, 9, [0, 255, 0]),
    (9, 10, [0, 255, 85]),
    (10, 11, [0, 255, 170]),
    (11, 22, [0, 255, 255]),
    (22, 23, [0, 255, 255]),
    (11, 24, [0, 255, 255]),
    (8, 12, [0, 170, 255]),
    (12, 13, [0, 85, 255]),
    (13, 14, [0, 0, 255]),
    (14, 19, [0, 0, 255]),
    (19, 20, [0, 0, 255]),
    (14, 21, [0, 0, 255]),
    (1, 0, [255, 0, 170]),
    (0, 15, [255, 0, 255]),
    (15, 17, [170, 0, 255]),
    (0, 16, [85, 0, 255]),
    (16, 18, [0, 0, 255]),
];

const RAW_LIMB_NAMES: &[(&str, &str, [u8; 3])] = &[
    ("hips", "spine", [0, 255, 0]),
    ("spine", "chest", [0, 255, 85]),
    ("chest", "neck", [0, 255, 170]),
    ("neck", "head", [0, 0, 255]),
    ("chest", "upper_arm.R", [255, 0, 0]),
    ("upper_arm.R", "forearm.R", [255, 170, 0]),
    ("forearm.R", "hand.R", [255, 255, 0]),
    ("chest", "upper_arm.L", [255, 85, 0]),
    ("upper_arm.L", "forearm.L", [170, 255, 0]),
    ("forearm.L", "hand.L", [85, 255, 0]),
    ("hips", "thigh.R", [0, 255, 85]),
    ("thigh.R", "shin.R", [0, 255, 170]),
    ("shin.R", "foot.R", [0, 255, 255]),
    ("hips", "thigh.L", [0, 170, 255]),
    ("thigh.L", "shin.L", [0, 85, 255]),
    ("shin.L", "foot.L", [0, 0, 255]),
];

fn set_pixel(buf: &mut [u8], w: u32, h: u32, x: i64, y: i64, rgb: [u8; 3]) {
    if x < 0 || y < 0 || x >= w as i64 || y >= h as i64 {
        return;
    }
    let idx = ((y as u64 * w as u64 + x as u64) * 4) as usize;
    buf[idx] = rgb[0];
    buf[idx + 1] = rgb[1];
    buf[idx + 2] = rgb[2];
    buf[idx + 3] = 255;
}

fn draw_disc(buf: &mut [u8], w: u32, h: u32, cx: f64, cy: f64, r: i32, rgb: [u8; 3]) {
    if !cx.is_finite() || !cy.is_finite() || r < 0 {
        return;
    }
    let rf = r as f64;
    if cx < -rf || cy < -rf || cx >= w as f64 + rf || cy >= h as f64 + rf {
        return;
    }
    let cx_i = cx.round() as i64;
    let cy_i = cy.round() as i64;
    let r_i = r as i64;
    let r2 = r_i * r_i;
    for dy in -r_i..=r_i {
        for dx in -r_i..=r_i {
            if dx * dx + dy * dy <= r2 {
                set_pixel(buf, w, h, cx_i + dx, cy_i + dy, rgb);
            }
        }
    }
}

/// Liang-Barsky clip of segment `(x0, y0) -> (x1, y1)` against `[min_x, max_x] x [min_y, max_y]`.
/// Guarantees downstream rasterization steps are strictly bounded by canvas dimensions
/// while preserving true line slope for off-frame joints.
fn clip_segment_to_rect(
    p0: (f64, f64),
    p1: (f64, f64),
    bounds: (f64, f64, f64, f64),
) -> Option<(f64, f64, f64, f64)> {
    let (x0, y0) = p0;
    let (x1, y1) = p1;
    let (min_x, min_y, max_x, max_y) = bounds;
    if !x0.is_finite() || !y0.is_finite() || !x1.is_finite() || !y1.is_finite() {
        return None;
    }
    let dx = x1 - x0;
    let dy = y1 - y0;
    if !dx.is_finite() || !dy.is_finite() {
        return None;
    }
    let mut t0 = 0.0_f64;
    let mut t1 = 1.0_f64;
    let checks = [
        (-dx, x0 - min_x),
        (dx, max_x - x0),
        (-dy, y0 - min_y),
        (dy, max_y - y0),
    ];
    for (p, q) in checks {
        if p == 0.0 {
            if q < 0.0 {
                return None;
            }
        } else {
            let t = q / p;
            if p < 0.0 {
                if t > t1 {
                    return None;
                }
                if t > t0 {
                    t0 = t;
                }
            } else {
                if t < t0 {
                    return None;
                }
                if t < t1 {
                    t1 = t;
                }
            }
        }
    }
    Some((x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy))
}

#[allow(clippy::too_many_arguments)]
fn draw_thick_line(
    buf: &mut [u8],
    w: u32,
    h: u32,
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
    radius: i32,
    rgb: [u8; 3],
) {
    let margin = radius.max(0) as f64;
    let Some((cx0, cy0, cx1, cy1)) = clip_segment_to_rect(
        (x0, y0),
        (x1, y1),
        (-margin, -margin, w as f64 + margin, h as f64 + margin),
    ) else {
        return;
    };
    let dx = cx1 - cx0;
    let dy = cy1 - cy0;
    let max_steps = (w as u64 + h as u64 + (radius.max(0) as u64) * 4).max(1);
    let steps = (dx.abs().max(dy.abs()).ceil() as u64).clamp(1, max_steps);
    for s in 0..=steps {
        let t = s as f64 / steps as f64;
        let px = cx0 + dx * t;
        let py = cy0 + dy * t;
        draw_disc(buf, w, h, px, py, radius, rgb);
    }
}

pub fn rasterize_openpose(
    people: &[OpenPosePerson],
    width: u32,
    height: u32,
    format: &str,
    out_path: &Path,
) -> Result<(), McpError> {
    ensure_png_destination(out_path)?;
    if width == 0 || height == 0 {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            "OpenPose canvas width and height must be > 0",
        ));
    }
    let canvas_len = checked_canvas_len(width, height)?;
    let mut canvas = vec![0u8; canvas_len];
    for px in canvas.as_chunks_mut::<4>().0 {
        px[3] = 255;
    }

    let thickness = ((width.min(height) as f32) * 0.004).round().clamp(1.0, 5.0) as i32;
    let joint_r = (thickness + 1).clamp(2, 6);

    for person in people {
        let mut by_index: HashMap<usize, (f64, f64)> = HashMap::new();
        let mut by_name: HashMap<&str, (f64, f64)> = HashMap::new();

        for j in &person.joints {
            if j.occluded || !j.in_frame || !j.u.is_finite() || !j.v.is_finite() {
                continue;
            }
            let px = (j.u as f64) * (width as f64);
            let py = (j.v as f64) * (height as f64);
            if !px.is_finite() || !py.is_finite() {
                continue;
            }
            if let Some(idx) = j.index {
                by_index.insert(idx, (px, py));
            }
            by_name.insert(j.name.as_str(), (px, py));
        }

        if format.eq_ignore_ascii_case("RAW") {
            for (a, b, rgb) in RAW_LIMB_NAMES {
                if let (Some(&(x0, y0)), Some(&(x1, y1))) = (by_name.get(a), by_name.get(b)) {
                    draw_thick_line(&mut canvas, width, height, x0, y0, x1, y1, thickness, *rgb);
                }
            }
        } else {
            let table = if format.eq_ignore_ascii_case("BODY25") {
                BODY25_LIMBS
            } else {
                COCO18_LIMBS
            };
            for (ia, ib, rgb) in table {
                if let (Some(&(x0, y0)), Some(&(x1, y1))) = (by_index.get(ia), by_index.get(ib)) {
                    draw_thick_line(&mut canvas, width, height, x0, y0, x1, y1, thickness, *rgb);
                }
            }
        }

        for j in &person.joints {
            if j.occluded || !j.in_frame || !j.u.is_finite() || !j.v.is_finite() {
                continue;
            }
            let px = (j.u as f64) * (width as f64);
            let py = (j.v as f64) * (height as f64);
            draw_disc(&mut canvas, width, height, px, py, joint_r, [255, 255, 255]);
        }
    }

    write_rgba8_png(
        &Rgba8Image {
            width,
            height,
            pixels: canvas,
        },
        out_path,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_test_png(
        path: &Path,
        w: u32,
        h: u32,
        bit_depth: png::BitDepth,
        color: png::ColorType,
        data: &[u8],
    ) {
        let file = std::fs::File::create(path).unwrap();
        let mut enc = png::Encoder::new(std::io::BufWriter::new(file), w, h);
        enc.set_color(color);
        enc.set_depth(bit_depth);
        let mut writer = enc.write_header().unwrap();
        writer.write_image_data(data).unwrap();
    }

    fn decode_rgb_png(bytes: &[u8]) -> (u32, u32, png::BitDepth, png::ColorType, Vec<u8>) {
        let dec = png::Decoder::new(std::io::Cursor::new(bytes));
        let mut reader = dec.read_info().unwrap();
        let mut buf = vec![0; reader.output_buffer_size()];
        let info = reader.next_frame(&mut buf).unwrap();
        buf.truncate(info.buffer_size());
        (
            info.width,
            info.height,
            info.bit_depth,
            info.color_type,
            buf,
        )
    }

    #[test]
    fn test_16bit_grayscale_depth_downscales_to_8bit_preview_within_1024px() {
        let dir = std::env::temp_dir().join("mcp_png_test_depth");
        let _ = std::fs::create_dir_all(&dir);
        let path = dir.join("depth_2k.png");

        let (w, h) = (2048u32, 1024u32);
        let mut raw = vec![0u8; (w * h * 2) as usize];
        for y in 0..h {
            for x in 0..w {
                let val: u16 = if x < w / 2 { 60000 } else { 10000 };
                let idx = ((y * w + x) * 2) as usize;
                raw[idx..idx + 2].copy_from_slice(&val.to_be_bytes());
            }
        }
        write_test_png(
            &path,
            w,
            h,
            png::BitDepth::Sixteen,
            png::ColorType::Grayscale,
            &raw,
        );

        let b64 = make_preview_png_base64(&path, 1024).unwrap();
        let decoded = base64::engine::general_purpose::STANDARD
            .decode(&b64)
            .unwrap();
        let (pw, ph, depth, _ctype, pixels) = decode_rgb_png(&decoded);
        assert_eq!((pw, ph), (1024, 512));
        assert_eq!(depth, png::BitDepth::Eight);

        let stride = pixels.len() / (pw * ph) as usize;
        let left_lum = pixels[((256 * pw + 200) as usize) * stride];
        let right_lum = pixels[((256 * pw + 800) as usize) * stride];
        assert!(left_lum > 200 && right_lum < 60 && left_lum > right_lum);
    }

    #[test]
    fn test_stitch_quad_view_combines_four_distinct_quadrants() {
        let dir = std::env::temp_dir().join("mcp_png_test_quad");
        let _ = std::fs::create_dir_all(&dir);
        let colors = [
            [255u8, 0, 0, 255],
            [0, 255, 0, 255],
            [0, 0, 255, 255],
            [255, 255, 0, 255],
        ];
        let mut paths = Vec::new();
        for (i, c) in colors.iter().enumerate() {
            let p = dir.join(format!("q{}.png", i));
            let mut data = Vec::with_capacity(64 * 32 * 4);
            for _ in 0..(64 * 32) {
                data.extend_from_slice(c);
            }
            write_test_png(
                &p,
                64,
                32,
                png::BitDepth::Eight,
                png::ColorType::Rgba,
                &data,
            );
            paths.push(p);
        }

        let out = dir.join("quad_out.png");
        let dims = stitch_quad_view([&paths[0], &paths[1], &paths[2], &paths[3]], &out).unwrap();
        assert_eq!(dims, (128, 64));

        let bytes = std::fs::read(&out).unwrap();
        let (ow, oh, _, _, px) = decode_rgb_png(&bytes);
        assert_eq!((ow, oh), (128, 64));
        let bpp = px.len() / (ow * oh) as usize;
        let sample = |x: u32, y: u32| -> [u8; 3] {
            let i = ((y * ow + x) as usize) * bpp;
            [px[i], px[i + 1], px[i + 2]]
        };
        assert_eq!(sample(20, 10), [255, 0, 0]);
        assert_eq!(sample(90, 10), [0, 255, 0]);
        assert_eq!(sample(20, 45), [0, 0, 255]);
        assert_eq!(sample(90, 45), [255, 255, 0]);
    }

    #[test]
    fn test_rasterize_openpose_draws_multi_person_limbs_and_joints() {
        let dir = std::env::temp_dir().join("mcp_png_test_pose");
        let _ = std::fs::create_dir_all(&dir);
        let out = dir.join("pose.png");

        let person_a = OpenPosePerson {
            armature: "A_Rig".to_string(),
            joints: vec![
                ProjectedJoint {
                    index: Some(1),
                    name: "neck".into(),
                    u: 0.25,
                    v: 0.30,
                    occluded: false,
                    in_frame: true,
                },
                ProjectedJoint {
                    index: Some(2),
                    name: "r_shoulder".into(),
                    u: 0.35,
                    v: 0.30,
                    occluded: false,
                    in_frame: true,
                },
            ],
        };
        let person_b = OpenPosePerson {
            armature: "B_Rig".to_string(),
            joints: vec![
                ProjectedJoint {
                    index: Some(1),
                    name: "neck".into(),
                    u: 0.70,
                    v: 0.50,
                    occluded: false,
                    in_frame: true,
                },
                ProjectedJoint {
                    index: Some(8),
                    name: "r_hip".into(),
                    u: 0.70,
                    v: 0.70,
                    occluded: false,
                    in_frame: true,
                },
            ],
        };

        rasterize_openpose(&[person_a, person_b], 200, 100, "COCO18", &out).unwrap();
        let bytes = std::fs::read(&out).unwrap();
        let (ow, oh, _, _, px) = decode_rgb_png(&bytes);
        assert_eq!((ow, oh), (200, 100));
        let bpp = px.len() / (ow * oh) as usize;
        let is_lit = |x: u32, y: u32| {
            let i = ((y * ow + x) as usize) * bpp;
            px[i] > 0 || px[i + 1] > 0 || px[i + 2] > 0
        };
        assert!(is_lit(60, 30));
        assert!(is_lit(140, 60));
        assert!(!is_lit(5, 5));
    }

    #[test]
    fn test_stitch_storyboard_tiles_arbitrary_count_into_grid() {
        let dir = std::env::temp_dir().join("mcp_png_test_storyboard");
        let _ = std::fs::create_dir_all(&dir);
        let colors = [
            [200u8, 0, 0, 255],
            [0, 200, 0, 255],
            [0, 0, 200, 255],
            [200, 200, 0, 255],
            [200, 0, 200, 255],
        ];
        let mut paths = Vec::new();
        for (i, c) in colors.iter().enumerate() {
            let p = dir.join(format!("cut_{}.png", i));
            let mut data = Vec::with_capacity(64 * 36 * 4);
            for _ in 0..(64 * 36) {
                data.extend_from_slice(c);
            }
            write_test_png(
                &p,
                64,
                36,
                png::BitDepth::Eight,
                png::ColorType::Rgba,
                &data,
            );
            paths.push(p);
        }
        let path_refs: Vec<&Path> = paths.iter().map(|p| p.as_path()).collect();
        let out = dir.join("storyboard.png");
        let dims = stitch_storyboard(&path_refs, 3, &out).unwrap();
        assert_eq!(dims, (192, 72));
        let bytes = std::fs::read(&out).unwrap();
        let (ow, oh, _, _, px) = decode_rgb_png(&bytes);
        assert_eq!((ow, oh), (192, 72));
        let bpp = px.len() / (ow * oh) as usize;
        let sample = |x: u32, y: u32| -> [u8; 3] {
            let i = ((y * ow + x) as usize) * bpp;
            [px[i], px[i + 1], px[i + 2]]
        };
        assert_eq!(sample(32, 18), [200, 0, 0]);
        assert_eq!(sample(96, 18), [0, 200, 0]);
        assert_eq!(sample(160, 18), [0, 0, 200]);
        assert_eq!(sample(32, 54), [200, 200, 0]);
        assert_eq!(sample(96, 54), [200, 0, 200]);
        assert!(sample(160, 54)[0] < 30 && sample(160, 54)[1] < 30 && sample(160, 54)[2] < 30);
    }
    #[test]
    fn test_wave4_canvas_overflow_and_max_pixel_bound_rejected() {
        let dir = std::env::temp_dir().join("mcp_png_test_wave4_overflow");
        let _ = std::fs::create_dir_all(&dir);
        let out = dir.join("overflow.png");
        let _ = std::fs::remove_file(&out);

        assert_eq!(checked_canvas_len(4096, 4096).unwrap(), 16_777_216 * 4);
        assert!(checked_canvas_len(65536, 65536).is_err());
        assert!(checked_canvas_len(4097, 4096).is_err());
        assert!(checked_canvas_len(0, 10).is_err());

        for (w, h) in [(65536u32, 65536u32), (4097, 4096), (65_536, 4096)] {
            let err = rasterize_openpose(&[], w, h, "COCO18", &out).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}x{}", w, h);
            assert!(!out.exists());
        }
        rasterize_openpose(&[], 64, 64, "COCO18", &out).unwrap();
        assert!(out.exists());
    }

    fn crc32_png(bytes: &[u8]) -> u32 {
        let mut crc: u32 = 0xFFFF_FFFF;
        for &b in bytes {
            crc ^= b as u32;
            for _ in 0..8 {
                if crc & 1 != 0 {
                    crc = (crc >> 1) ^ 0xEDB8_8320;
                } else {
                    crc >>= 1;
                }
            }
        }
        !crc
    }

    #[test]
    fn test_wave5_png_header_dimensions_rejected_before_buffer_allocation() {
        let dir = std::env::temp_dir().join("mcp_png_test_wave5_header_cap");
        let _ = std::fs::create_dir_all(&dir);
        let path = dir.join("huge_ihdr_only.png");
        let mut png_bytes = vec![137, 80, 78, 71, 13, 10, 26, 10];
        let mut push_chunk = |kind: &[u8; 4], data: &[u8]| {
            png_bytes.extend_from_slice(&(data.len() as u32).to_be_bytes());
            let mut body = Vec::with_capacity(4 + data.len());
            body.extend_from_slice(kind);
            body.extend_from_slice(data);
            png_bytes.extend_from_slice(&body);
            png_bytes.extend_from_slice(&crc32_png(&body).to_be_bytes());
        };
        let mut ihdr = Vec::new();
        ihdr.extend_from_slice(&65536u32.to_be_bytes());
        ihdr.extend_from_slice(&65536u32.to_be_bytes());
        ihdr.extend_from_slice(&[8, 6, 0, 0, 0]);
        push_chunk(b"IHDR", &ihdr);
        push_chunk(b"IDAT", &[]);
        push_chunk(b"IEND", &[]);
        std::fs::write(&path, &png_bytes).unwrap();
        assert!(png_bytes.len() < 64, "header-only PNG fixture must stay tiny");

        let err = match load_png_as_rgba8(&path) {
            Ok(_) => panic!("oversized IHDR must be rejected before buffer allocation"),
            Err(err) => err,
        };
        assert_eq!(err.code, ErrorCode::InvalidParams, "{}", err.message);
        assert!(
            err.message.contains("exceeds maximum allowed pixel count"),
            "{}",
            err.message
        );
    }

    #[test]
    fn test_wave7_png_ops_reject_non_png_destination_without_touching_file() {
        let dir = std::env::temp_dir().join("mcp_png_test_wave7_ext");
        let _ = std::fs::create_dir_all(&dir);
        let blend = dir.join("saved.blend");
        std::fs::write(&blend, b"BLENDER_SENTINEL").unwrap();

        let err = rasterize_openpose(&[], 8, 8, "COCO18", &blend).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert_eq!(std::fs::read(&blend).unwrap(), b"BLENDER_SENTINEL");

        let tile = dir.join("tile.png");
        let data = vec![255u8; 8 * 8 * 4];
        write_test_png(
            &tile,
            8,
            8,
            png::BitDepth::Eight,
            png::ColorType::Rgba,
            &data,
        );
        let t = tile.as_path();
        let err = stitch_quad_view([t, t, t, t], &blend).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert_eq!(std::fs::read(&blend).unwrap(), b"BLENDER_SENTINEL");
        let err = stitch_storyboard(&[t], 1, &blend).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert_eq!(std::fs::read(&blend).unwrap(), b"BLENDER_SENTINEL");

        let upper = dir.join("pose.PNG");
        rasterize_openpose(&[], 8, 8, "COCO18", &upper).unwrap();
        assert!(std::fs::read(&upper)
            .unwrap()
            .starts_with(&[0x89, b'P', b'N', b'G']));
    }

}
