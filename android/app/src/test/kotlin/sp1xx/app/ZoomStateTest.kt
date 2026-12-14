package sp1xx.app

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.max

/**
 * The zoom of the larger preview ([ZoomState]): fit, zooming about a point,
 * the limits, keeping the sheet in view, double taps and resizing.
 */
class ZoomStateTest {
    private val eps = 1e-3f

    /** An A4 sheet at 300 dpi in a phone-sized view, 8 pixels of margin. */
    private fun a4(viewW: Float = 1080f, viewH: Float = 1800f) =
        ZoomState(2480f, 3507f, margin = 8f, maxPixels = 2f).apply { resize(viewW, viewH) }

    /** The content point under view point ([x], [y]). */
    private fun ZoomState.content(x: Float, y: Float) = floatArrayOf((x - offsetX) / scale, (y - offsetY) / scale)

    @Test
    fun startsAtFitCentred() {
        val z = a4()
        val fit = minOf((1080f - 16f) / 2480f, (1800f - 16f) / 3507f)
        assertEquals(fit, z.fit, eps)
        assertEquals(fit, z.scale, eps)
        assertTrue(z.atFit)
        assertEquals((1080f - 2480f * fit) / 2, z.offsetX, eps)
        assertEquals((1800f - 3507f * fit) / 2, z.offsetY, eps)
        assertEquals(z.fit, z.minScale, 0f)
    }

    @Test
    fun noViewSizeYet() {
        val z = ZoomState(2480f, 3507f, margin = 8f)
        assertEquals(1f, z.fit, 0f)
        z.resize(500f, 500f) // the first size: fit
        assertEquals((500f - 16f) / 3507f, z.scale, eps)
    }

    @Test
    fun zoomKeepsTheFocusPointStill() {
        val z = a4()
        z.zoomAt(3f, 500f, 900f)
        val before = z.content(300f, 700f)
        z.zoomAt(1.7f, 300f, 700f)
        assertArrayEquals(before, z.content(300f, 700f), 0.01f)
        val again = z.content(800f, 400f)
        z.zoomAt(0.8f, 800f, 400f)
        assertArrayEquals(again, z.content(800f, 400f), 0.01f)
    }

    @Test
    fun movingPinchKeepsTheSameContentBetweenTheFingers() {
        val z = a4()
        val before = z.content(520f, 950f)
        z.zoomAt(2.5f, 650f, 830f, dx = 130f, dy = -120f)
        assertArrayEquals(before, z.content(650f, 830f), 0.01f)
        z.zoomAt(1f, 600f, 900f, dx = -50f, dy = 70f)
        assertArrayEquals(before, z.content(600f, 900f), 0.01f)
        z.zoomAt(10f, 710f, 850f, dx = 110f, dy = -50f)
        assertEquals(z.maxScale, z.scale, eps)
        assertArrayEquals(before, z.content(710f, 850f), 0.01f)
    }

    @Test
    fun zoomStaysWithinItsLimits() {
        val z = a4()
        z.zoomAt(0.1f, 500f, 500f)
        assertEquals(z.fit, z.scale, eps)
        z.zoomAt(1000f, 500f, 500f)
        assertEquals(2f, z.scale, eps) // 2 screen pixels a pixel of the 300-dpi picture
        assertEquals(max(4 * z.fit, 2f), z.maxScale, eps)
        // small content: up to 4 x fit
        val small = ZoomState(100f, 100f).apply { resize(1000f, 1000f) }
        assertEquals(10f, small.fit, eps)
        assertEquals(40f, small.maxScale, eps)
        small.zoomAt(100f, 500f, 500f)
        assertEquals(40f, small.scale, eps)
    }

    @Test
    fun aSmallerAxisStaysCentred() {
        val z = a4(1800f, 1080f) // landscape: the sheet is narrower than the view at fit
        val x = z.offsetX
        z.panBy(300f, 200f)
        assertEquals(x, z.offsetX, eps)
        assertEquals(8f, z.offsetY, eps) // limited by the height: its margin
        z.zoomAt(1.2f, 100f, 540f) // still narrower than the view: centred again
        assertTrue(2480f * z.scale < 1800f)
        assertEquals((1800f - 2480f * z.scale) / 2, z.offsetX, eps)
    }

    @Test
    fun noGapOpensAtAnEdge() {
        val z = a4()
        z.zoomTo(1f, 540f, 900f)
        z.panBy(1e6f, 1e6f)
        assertEquals(0f, z.offsetX, eps)
        assertEquals(0f, z.offsetY, eps)
        z.panBy(-1e7f, -1e7f)
        assertEquals(1080f - 2480f, z.offsetX, eps)
        assertEquals(1800f - 3507f, z.offsetY, eps)
        val r = z.offsetRange()
        assertArrayEquals(floatArrayOf(1080f - 2480f, 0f, 1800f - 3507f, 0f), r, eps)
        z.moveTo(-100f, 5f) // within on x, too far on y
        assertEquals(-100f, z.offsetX, eps)
        assertEquals(0f, z.offsetY, eps)
    }

    @Test
    fun zoomingNearAnEdgeKeepsTheSheetInView() {
        val z = a4()
        z.zoomTo(1f, 0f, 0f) // about the view's corner, outside the sheet at fit
        assertTrue(z.offsetX <= 0f && z.offsetX >= 1080f - 2480f)
        assertTrue(z.offsetY <= 0f && z.offsetY >= 1800f - 3507f)
    }

    @Test
    fun doubleTapZoomsInThenBackToFit() {
        val z = a4()
        assertEquals(2.5f * z.fit, z.doubleTapTarget(), eps)
        z.zoomAt(1.01f, 540f, 900f) // a pinch that hardly moved: still about fit
        assertTrue(z.atFit)
        assertEquals(2.5f * z.fit, z.doubleTapTarget(), eps)
        z.zoomTo(2.5f * z.fit, 200f, 300f)
        assertFalse(z.atFit)
        assertEquals(z.fit, z.doubleTapTarget(), eps)
        z.zoomTo(z.doubleTapTarget(), 200f, 300f) // back: fit and centred, wherever the tap was
        val fitted = a4()
        assertEquals(fitted.scale, z.scale, eps)
        assertEquals(fitted.offsetX, z.offsetX, eps)
        assertEquals(fitted.offsetY, z.offsetY, eps)
        // content smaller than the view: also 2.5 x fit (the maximum is 4 x fit)
        val small = ZoomState(100f, 100f, maxPixels = 2f).apply { resize(1000f, 1000f) }
        assertEquals(25f, small.doubleTapTarget(), eps)
        assertTrue(small.doubleTapTarget() <= small.maxScale)
    }

    @Test
    fun resizeAtFitStaysAtFit() {
        val z = a4()
        z.zoomAt(1.01f, 100f, 100f) // about fit counts as fit
        z.resize(1800f, 1080f) // turned to landscape
        val turned = a4(1800f, 1080f)
        assertEquals(turned.scale, z.scale, eps)
        assertEquals(turned.offsetX, z.offsetX, eps)
        assertEquals(turned.offsetY, z.offsetY, eps)
    }

    @Test
    fun resizeZoomedKeepsTheScaleAndTheCentre() {
        val z = a4()
        z.zoomTo(1f, 540f, 900f)
        z.panBy(-300f, -500f)
        val centre = z.content(540f, 900f)
        z.resize(1800f, 1080f)
        assertEquals(1f, z.scale, eps)
        assertArrayEquals(centre, z.content(900f, 540f), 0.01f)
    }

    @Test
    fun resizeZoomedKeepsTheScaleWithinTheNewLimits() {
        val z = a4()
        z.zoomTo(0.6f, 540f, 900f) // above fit (0.43) in this view
        z.resize(2160f, 3600f) // twice as large: fit is now 0.87
        assertEquals(z.fit, z.scale, eps)
        assertEquals((2160f - 2480f * z.scale) / 2, z.offsetX, eps)
    }
}

/** The size of the larger preview and the supersampling of bold PDFs' previews (Pages.kt). */
class PreviewSizeTest {
    @Test
    fun largeSizeIs300Dpi() {
        // the height from the width, rounded as the preview rounds it (3507.4: not 3508)
        assertArrayEquals(intArrayOf(2480, 3507), largeSize(Paper.A4))
        assertArrayEquals(intArrayOf(2550, 3300), largeSize(Paper.LETTER))
        assertArrayEquals(intArrayOf(1240, 1748), largeSize(Paper.A6))
    }

    @Test
    fun largeSizeFitsTheGpu() {
        assertArrayEquals(intArrayOf(2487, 4096), largeSize(Paper.LEGAL)) // about 292 dpi
        for (p in Paper.entries) {
            val (w, h) = largeSize(p).let { it[0] to it[1] }
            assertTrue(p.label, max(w, h) <= LARGE_MAX_SIDE)
            assertEquals(p.label, Math.round(w * p.heightPt / p.widthPt).toInt(), h)
        }
    }

    @Test
    fun boldSupersample() {
        for (p in Paper.entries) {
            assertEquals(p.label, 8, boldSupersample(p, 480)) // the small preview, as before
            assertEquals(p.label, 1, boldSupersample(p, Math.round(p.widthPt / 72 * 600).toInt()))
            assertEquals(p.label, 1, boldSupersample(p, Math.round(p.widthPt / 72 * 1200).toInt()))
        }
        for (p in Paper.entries - Paper.LEGAL) assertEquals(p.label, 2, boldSupersample(p, largeSize(p)[0]))
        assertEquals(2, boldSupersample(Paper.A4, 2480))
        assertEquals(4, boldSupersample(Paper.LEGAL, largeSize(Paper.LEGAL)[0])) // under 300 dpi
        assertEquals(4, boldSupersample(Paper.A4, 1240))
    }
}
