package sp1xx.app

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Rect
import android.graphics.pdf.PdfDocument
import java.io.DataOutputStream
import java.io.OutputStream
import java.nio.ByteBuffer
import java.util.zip.CRC32
import java.util.zip.Deflater
import java.util.zip.DeflaterOutputStream

/** Writing scans: 8-bit grey/RGB PNG with the resolution, JPEG and PDF. */
object ImageFiles {

    /** A PNG of the raw scan (true 8-bit grey for grey scans), with its dpi. */
    fun writePng(scan: Printer.Scan, out: OutputStream) {
        val bpp = if (scan.color) 3 else 1
        val data = DataOutputStream(out)
        data.write(byteArrayOf(0x89.toByte(), 'P'.code.toByte(), 'N'.code.toByte(), 'G'.code.toByte(),
            0x0d, 0x0a, 0x1a, 0x0a))
        chunk(data, "IHDR", java.io.ByteArrayOutputStream().also {
            val d = DataOutputStream(it)
            d.writeInt(scan.width)
            d.writeInt(scan.height)
            d.writeByte(8)                      // bit depth
            d.writeByte(if (scan.color) 2 else 0) // RGB or grey
            d.writeByte(0)
            d.writeByte(0)
            d.writeByte(0)
        }.toByteArray())
        val ppm = Math.round(scan.dpi / 0.0254).toInt()
        chunk(data, "pHYs", java.io.ByteArrayOutputStream().also {
            val d = DataOutputStream(it)
            d.writeInt(ppm)
            d.writeInt(ppm)
            d.writeByte(1) // metre
        }.toByteArray())
        // compressed data goes out as a series of 1 MB IDAT chunks
        val idat = object : OutputStream() {
            val buf = ByteArray(1 shl 20)
            var n = 0
            override fun write(b: Int) {
                if (n == buf.size) flush()
                buf[n++] = b.toByte()
            }
            override fun write(b: ByteArray, off: Int, len: Int) {
                var o = off
                var left = len
                while (left > 0) {
                    if (n == buf.size) flush()
                    val k = minOf(left, buf.size - n)
                    System.arraycopy(b, o, buf, n, k)
                    n += k; o += k; left -= k
                }
            }
            override fun flush() {
                if (n > 0) chunk(data, "IDAT", buf.copyOf(n))
                n = 0
            }
            override fun close() = flush() // the PNG stream stays open
        }
        DeflaterOutputStream(idat, Deflater(6), 1 shl 16).use { z ->
            val row = ByteArray(scan.width * bpp)
            val prev = ByteArray(row.size)
            val filtered = ByteArray(row.size)
            val src: ByteBuffer = scan.pixels.duplicate()
            for (y in 0 until scan.height) {
                src.position(y * row.size)
                src.get(row)
                // filter type 2 (Up): good for scanned paper
                for (i in row.indices) filtered[i] = (row[i] - prev[i]).toByte()
                z.write(2)
                z.write(filtered)
                System.arraycopy(row, 0, prev, 0, row.size)
            }
        }
        chunk(data, "IEND", ByteArray(0))
        data.flush()
    }

    private fun chunk(out: DataOutputStream, type: String, body: ByteArray) {
        val t = type.toByteArray(Charsets.US_ASCII)
        out.writeInt(body.size)
        out.write(t)
        out.write(body)
        val crc = CRC32()
        crc.update(t)
        crc.update(body)
        out.writeInt(crc.value.toInt())
    }

    /** The scan as an ARGB bitmap (scaled down by [step] for previews). */
    fun bitmap(scan: Printer.Scan, step: Int = 1): Bitmap {
        val w = scan.width / step
        val h = scan.height / step
        val bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
        val bpp = if (scan.color) 3 else 1
        val src = scan.pixels.duplicate()
        val line = ByteArray(scan.width * bpp)
        val px = IntArray(w)
        for (y in 0 until h) {
            src.position(y * step * line.size)
            src.get(line)
            for (x in 0 until w) {
                val i = x * step * bpp
                val r = line[i].toInt() and 0xff
                px[x] = if (bpp == 1) (0xff shl 24) or (r shl 16) or (r shl 8) or r
                else (0xff shl 24) or (r shl 16) or ((line[i + 1].toInt() and 0xff) shl 8) or
                    (line[i + 2].toInt() and 0xff)
            }
            bmp.setPixels(px, 0, w, 0, y, w, 1)
        }
        return bmp
    }

    fun writeJpeg(scan: Printer.Scan, out: OutputStream) {
        val bmp = bitmap(scan)
        try {
            bmp.compress(Bitmap.CompressFormat.JPEG, 90, out)
        } finally {
            bmp.recycle()
        }
    }

    /** A one-page PDF at the scan's real size. */
    fun writePdf(scan: Printer.Scan, out: OutputStream) {
        val bmp = bitmap(scan)
        val doc = PdfDocument()
        try {
            val wPt = scan.width * 72 / scan.dpi
            val hPt = scan.height * 72 / scan.dpi
            val page = doc.startPage(PdfDocument.PageInfo.Builder(wPt, hPt, 1).create())
            val c: Canvas = page.canvas
            c.drawBitmap(bmp, null, Rect(0, 0, wPt, hPt), Paint(Paint.FILTER_BITMAP_FLAG))
            doc.finishPage(page)
            doc.writeTo(out)
        } finally {
            doc.close()
            bmp.recycle()
        }
    }
}
