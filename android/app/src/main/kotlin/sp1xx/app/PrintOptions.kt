package sp1xx.app

/** What the user chose for a job (keys/values as in the desktop PPD). */
data class PrintOptions(
    val paper: Paper = Paper.A4,
    val copies: Int = 1,
    val xdpi: Int = 600,              // 600 or 1200 (1200 x 600 dpi)
    val halftone: String = "Photo",   // Photo, Text, Graphics, Diffusion, Threshold
    val tonerSave: Boolean = false,
    val scanText: String = "Off",     // Off, Darker, Bold, Bolder (scanned pages darker, bolder)
    val mediaType: String = "PlainAndRecycle",
    val collate: Boolean = true,
    val duplex: String = "none",      // none, long, short
    val capture: String? = null,      // debug builds: write the stream here
    val file: String? = null,         // network printing: write the stream here
) {
    fun native(): Array<String> = arrayOf(
        "copies=$copies",
        "collate=$collate",
        "duplex=$duplex",
        "RicohHalftone=$halftone",
        "RicohTonerSave=" + if (tonerSave) "True" else "False",
        "RicohScanText=$scanText",
        "MediaType=$mediaType",
    ) + listOfNotNull(capture?.let { "capture=$it" } ?: file?.let { "file=$it" })

    companion object {
        val HALFTONES = listOf("Photo", "Text", "Graphics", "Diffusion", "Threshold")
        /** RicohScanText values; index = the "scanText" preference = the level (0 off, 1..3). */
        val SCAN_TEXT = listOf("Off", "Darker", "Bold", "Bolder")
        val MEDIA_TYPES = listOf(
            "PlainAndRecycle", "Plain", "Recycle", "Thin", "Thick1", "Thick",
            "Envelope", "Transparency",
        )
    }
}
