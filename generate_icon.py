"""
生成 TerraLock ICO 图标（16x16, 32x32, 48x48, 64x64）
纯 Python，不依赖 Pillow，输出 .ico 文件
"""
import struct
import zlib


def create_square_svg(size: int) -> bytes:
    """生成指定尺寸的 SVG（内联 PNG 用）"""
    # 我们用程序化方式创建 RGBA 像素数据
    pass


def create_rgba_pixel_data(
    size: int,
    bg_color=(2, 6, 11, 255),
    accent=(69, 230, 255, 255),
    light=(154, 247, 255, 200),
):
    """
    生成 TerraLock 风格的 64x64 RGBA 像素数据
    程序化绘制：圆角矩形背景 + 地球 + 锁
    """
    # 扩展尺寸到 128x128 用于高质量缩放
    base = size * 2
    pixels = bytearray(base * base * 4)  # RGBA

    def set_pixel(x, y, r, g, b, a=255):
        idx = (y * base + x) * 4
        pixels[idx] = r
        pixels[idx + 1] = g
        pixels[idx + 2] = b
        pixels[idx + 3] = a

    def blend(x, y, r, g, b, a):
        idx = (y * base + x) * 4
        if a == 0:
            return
        ra, ga, ba = pixels[idx + 3], pixels[idx + 3], pixels[idx + 3]
        # 错误修复：应该是 pixels[idx], pixels[idx+1], pixels[idx+2]
        pr, pg, pb = pixels[idx], pixels[idx + 1], pixels[idx + 2]
        alpha = a / 255.0
        pixels[idx] = int(pr * (1 - alpha) + r * alpha)
        pixels[idx + 1] = int(pg * (1 - alpha) + g * alpha)
        pixels[idx + 2] = int(pb * (1 - alpha) + b * alpha)
        pixels[idx + 3] = 255

    # 圆角矩形背景
    cx, cy = base / 2, base / 2
    radius = base / 2 - 4
    for y in range(base):
        for x in range(base):
            dx = (x - cx) / radius
            dy = (y - cy) / radius
            dist = (dx * dx + dy * dy) ** 0.5
            if dist <= 1.0:
                set_pixel(x, y, *bg_color)

    # 地球
    globe_r = base * 0.28
    for y in range(base):
        for x in range(base):
            dx = (x - cx * 0.95) / globe_r
            dy = (y - cy * 0.9) / globe_r
            if dx * dx + dy * dy <= 1.0:
                # 填充地球颜色
                blend(x, y, 69, 230, 255, 180)
                # 经线
                dist_from_center = (dx * dx + dy * dy) ** 0.5
                if dist_from_center > 0.8:
                    blend(x, y, 69, 230, 255, 255)

    # 锁图标
    lock_x = int(cx * 1.05)
    lock_y = int(cy * 1.05)
    lock_w, lock_h = int(base * 0.08), int(base * 0.07)
    for y in range(lock_y, lock_y + lock_h):
        for x in range(lock_x - lock_w // 2, lock_x + lock_w // 2):
            if 0 <= y < base and 0 <= x < base:
                blend(x, y, 69, 230, 255, 240)

    # 锁钩
    hook_r = base * 0.05
    for angle in range(0, 180):
        rad = angle * 3.14159 / 180
        hx = lock_x + int(hook_r * 0.5 * (1 - 2 * (angle / 180)))
        hy = lock_y - int(hook_r + hook_r * 0.5 * (1 - 2 * (angle / 180))**2)
        if 0 <= hy < base and 0 <= hx < base:
            blend(hx, hy, 69, 230, 255, 240)

    return bytes(pixels)


def rgba_to_png(rgba_bytes: bytes, width: int, height: int) -> bytes:
    """将 RGBA 字节数据转换为 PNG 格式（纯 Python 实现）"""
    import io
    try:
        from io import BytesIO as IO
    except ImportError:
        from io import BytesIO as IO
    
    # 使用 zlib 压缩
    raw_data = b""
    for y in range(height):
        raw_data += b"\x00"  # filter: None
        for x in range(width):
            idx = (y * width + x) * 4
            raw_data += rgba_bytes[idx:idx + 4]
    
    compressed = zlib.compress(raw_data)
    
    # PNG 签名
    png = b"\x89PNG\r\n\x1a\n"
    
    # IHDR
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xffffffff
    png += struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    
    # IDAT
    idat_crc = zlib.crc32(b"IDAT" + compressed) & 0xffffffff
    png += struct.pack(">I", len(compressed)) + b"IDAT" + compressed + struct.pack(">I", idat_crc)
    
    # IEND
    iend_crc = zlib.crc32(b"IEND") & 0xffffffff
    png += struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    
    return png


def create_ico(png_data_list: list, sizes: list) -> bytes:
    """创建 ICO 文件（多尺寸）"""
    ico = b""
    
    # ICO 头部
    ico += struct.pack("<HHH", 0, 1, len(sizes))  # reserved, type(1=ico), count
    
    # 图片目录
    for png_data, size in zip(png_data_list, sizes):
        ico += struct.pack("BBBB", size, size, 0, 0)  # 0 = 256 for 256+
        ico += struct.pack("BBBB", size, size, 0, 0)
        ico += struct.pack("<I", len(png_data))
        offset = 6 + len(sizes) * 16
        ico += struct.pack("<I", offset)
    
    # 图片数据
    for png_data in png_data_list:
        ico += png_data
    
    return ico


def main():
    sizes = [16, 32, 48, 64]
    png_list = []
    
    for size in sizes:
        print(f"生成 {size}x{size}...")
        rgba = create_rgba_pixel_data(size)
        png = rgba_to_png(rgba, size * 2, size * 2)  # 双倍分辨率
        png_list.append(png)
    
    ico_data = create_ico(png_list, sizes)
    
    output_path = "src/TerraLock.ico"
    with open(output_path, "wb") as f:
        f.write(ico_data)
    
    print(f"✅ ICO 文件已生成: {output_path}")
    print(f"   尺寸: {len(ico_data)} bytes")


if __name__ == "__main__":
    main()
