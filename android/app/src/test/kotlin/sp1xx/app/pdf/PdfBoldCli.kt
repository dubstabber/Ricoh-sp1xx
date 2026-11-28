package sp1xx.app.pdf

import java.io.File

/**
 * For trying the bold rewrite on files by hand (test code, not in the app):
 * PdfBoldCli INPUT STRENGTH OUTPUT [PASSWORD]. An encrypted input is
 * decrypted first (with PASSWORD, else an empty one).
 */
object PdfBoldCli {
    @JvmStatic
    fun main(args: Array<String>) {
        if (args.size !in 3..4) {
            System.err.println("usage: PdfBoldCli INPUT STRENGTH OUTPUT [PASSWORD]")
            System.exit(2)
        }
        val t0 = System.nanoTime()
        var input = File(args[0])
        val plain = File(args[2] + ".plain")
        try {
            val stats = try {
                PdfBold.make(input, args[1].toDouble(), File(args[2]))
            } catch (_: PdfBold.Encrypted) {
                when (val r = PdfDecryptor.decrypt(input, args.getOrElse(3) { "" }, plain)) {
                    PdfDecryptor.Result.Decrypted -> {}
                    else -> { println("cannot decrypt: $r"); System.exit(1) }
                }
                input = plain
                PdfBold.make(input, args[1].toDouble(), File(args[2]))
            }
            val ms = (System.nanoTime() - t0) / 1_000_000
            println("pages=${stats.pages} streams=${stats.streams} shows=${stats.shows} unreadable=${stats.unreadable} in $ms ms")
        } catch (e: Exception) {
            println("failed: ${e.javaClass.simpleName}: ${e.message}")
            System.exit(1)
        } finally {
            plain.delete()
        }
    }
}
