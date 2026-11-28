package sp1xx.app

/** What the user chose for a job (keys/values as in the desktop PPD). */
data class PrintOptions(
    val paper: Paper = Paper.A4,
    val copies: Int = 1,
    val xdpi: Int = 600,              // 600 or 1200 (1200 x 600 dpi)
    val halftone: String = "Photo",   // Photo, Text, Graphics, Diffusion, Threshold
    val tonerSave: Boolean = false,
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
        "MediaType=$mediaType",
    ) + listOfNotNull(capture?.let { "capture=$it" } ?: file?.let { "file=$it" })

    companion object {
        val HALFTONES = listOf(
            "Photo" to "Photo (smooth greys)",
            "Text" to "Text (fine detail)",
            "Graphics" to "Graphics (line screen)",
            "Diffusion" to "Error diffusion",
            "Threshold" to "Black and white only",
        )
        val MEDIA_TYPES = listOf(
            "PlainAndRecycle" to "Plain & Recycled",
            "Plain" to "Plain",
            "Recycle" to "Recycled",
            "Thin" to "Thin",
            "Thick1" to "Thick",
            "Thick" to "Heavy (card stock)",
            "Envelope" to "Envelope",
            "Transparency" to "Transparency",
        )
    }
}
