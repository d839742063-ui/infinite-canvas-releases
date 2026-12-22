using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;

// Reads one shared asset and writes only the encoded preview to stdout.
// Unsupported inputs are left to the original-file path in the mobile server.
internal static class CanvasThumbnail
{
    private const int MaxEdge = 640;

    private static int Main(string[] args)
    {
        try
        {
            if (args.Length != 1 || !Path.IsPathRooted(args[0]) ||
                !String.Equals(Path.GetExtension(args[0]), ".bin", StringComparison.OrdinalIgnoreCase))
                return 1;
            using (var file = new FileStream(args[0], FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete))
            {
                if (file.Length < 24 || file.Length > 64L * 1024 * 1024 || !Supported(file)) return 2;
                file.Position = 0;
                using (Image source = Image.FromStream(file, false, false))
                {
                    if (!ValidSize(source.Width, source.Height)) return 2;
                    double scale = Math.Min(1.0, (double)MaxEdge / Math.Max(source.Width, source.Height));
                    int width = Math.Max(1, (int)Math.Round(source.Width * scale));
                    int height = Math.Max(1, (int)Math.Round(source.Height * scale));
                    using (var preview = new Bitmap(width, height, PixelFormat.Format32bppArgb))
                    {
                        using (var canvas = Graphics.FromImage(preview))
                        using (var attributes = new ImageAttributes())
                        {
                            attributes.SetWrapMode(WrapMode.TileFlipXY);
                            canvas.CompositingMode = CompositingMode.SourceCopy;
                            canvas.InterpolationMode = InterpolationMode.HighQualityBicubic;
                            canvas.PixelOffsetMode = PixelOffsetMode.Half;
                            canvas.DrawImage(source, new Rectangle(0, 0, width, height),
                                0, 0, source.Width, source.Height, GraphicsUnit.Pixel, attributes);
                        }
                        if (Array.IndexOf(source.PropertyIdList, 0x0112) >= 0)
                        {
                            int orientation = BitConverter.ToUInt16(source.GetPropertyItem(0x0112).Value, 0);
                            var transforms = new[] {
                                RotateFlipType.RotateNoneFlipNone, RotateFlipType.RotateNoneFlipX,
                                RotateFlipType.Rotate180FlipNone, RotateFlipType.RotateNoneFlipY,
                                RotateFlipType.Rotate90FlipX, RotateFlipType.Rotate90FlipNone,
                                RotateFlipType.Rotate270FlipX, RotateFlipType.Rotate270FlipNone
                            };
                            if (orientation >= 2 && orientation <= 8) preview.RotateFlip(transforms[orientation - 1]);
                        }
                        WritePreview(preview);
                    }
                }
            }
            return 0;
        }
        catch (Exception) { return 3; }
    }

    private static bool ValidSize(int w, int h)
    {
        return w > 0 && h > 0 && w <= 32768 && h <= 32768 && (long)w * h <= 40000000;
    }

    private static int ReadBigEndian(BinaryReader reader, int count)
    {
        int value = 0;
        while (count-- > 0) value = (value << 8) | reader.ReadByte();
        return value;
    }

    // Bound dimensions before invoking GDI+. Its PNG decoder treats APNG as a still.
    private static bool Supported(Stream stream)
    {
        using (var reader = new BinaryReader(stream, System.Text.Encoding.ASCII, true))
        {
            if (ReadBigEndian(reader, 2) == 0xffd8)
            {
                while (stream.Position < stream.Length && reader.ReadByte() == 0xff)
                {
                    int marker;
                    do { marker = reader.ReadByte(); } while (marker == 0xff);
                    int length = ReadBigEndian(reader, 2);
                    if (length < 2 || stream.Position + length - 2 > stream.Length) return false;
                    if (marker >= 0xc0 && marker <= 0xc2)
                        return length >= 8 && reader.ReadByte() == 8 &&
                            ValidSize(ReadBigEndian(reader, 2), ReadBigEndian(reader, 2));
                    if (marker == 0xda || marker == 0xd9) return false;
                    stream.Position += length - 2;
                }
                return false;
            }
            stream.Position = 0;
            if (reader.ReadUInt64() != 0x0a1a0a0d474e5089UL || ReadBigEndian(reader, 4) != 13 ||
                ReadBigEndian(reader, 4) != 0x49484452 ||
                !ValidSize(ReadBigEndian(reader, 4), ReadBigEndian(reader, 4))) return false;
            stream.Position = 33;
            for (int i = 0; i < 4096 && stream.Position < stream.Length; i++)
            {
                int size = ReadBigEndian(reader, 4);
                int type = ReadBigEndian(reader, 4);
                if (size < 0 || stream.Position + size + 4 > stream.Length) return false;
                if (type == 0x6163544c || type == 0x65584966) return false; // acTL or eXIf
                if (type == 0x49444154) return true; // IDAT
                stream.Position += size + 4;
            }
            return false;
        }
    }

    private static bool HasTransparency(Bitmap image)
    {
        var rect = new Rectangle(0, 0, image.Width, image.Height);
        var pixels = image.LockBits(rect, ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        try
        {
            var row = new byte[image.Width * 4];
            for (int y = 0; y < image.Height; y++)
            {
                Marshal.Copy(IntPtr.Add(pixels.Scan0, pixels.Stride * y), row, 0, row.Length);
                for (int i = 3; i < row.Length; i += 4)
                    if (row[i] != 255) return true;
            }
            return false;
        }
        finally { image.UnlockBits(pixels); }
    }

    private static void WritePreview(Bitmap image)
    {
        using (var output = new MemoryStream())
        {
            if (HasTransparency(image)) image.Save(output, ImageFormat.Png);
            else
            {
                var jpeg = Array.Find(ImageCodecInfo.GetImageEncoders(), c => c.FormatID == ImageFormat.Jpeg.Guid);
                using (var options = new EncoderParameters(1))
                {
                    options.Param[0] = new EncoderParameter(Encoder.Quality, 78L);
                    image.Save(output, jpeg, options);
                }
            }
            using (var target = Console.OpenStandardOutput()) output.WriteTo(target);
        }
    }
}
