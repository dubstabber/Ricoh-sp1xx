package sp1xx.app.pdf

import java.io.File

/**
 * For trying the decryptor on files by hand (test code, not in the app):
 * PdfDecryptCli INPUT PASSWORD OUTPUT. Prints Decrypted, WrongPassword or
 * Unsupported: reason.
 */
object PdfDecryptCli {
    @JvmStatic
    fun main(args: Array<String>) {
        if (args.size != 3) {
            System.err.println("usage: PdfDecryptCli INPUT PASSWORD OUTPUT")
            System.exit(2)
        }
        val t0 = System.nanoTime()
        val r = PdfDecryptor.decrypt(File(args[0]), args[1], File(args[2]))
        val ms = (System.nanoTime() - t0) / 1_000_000
        println(when (r) {
            PdfDecryptor.Result.Decrypted -> "Decrypted"
            PdfDecryptor.Result.WrongPassword -> "WrongPassword"
            is PdfDecryptor.Result.Unsupported -> "Unsupported(noPasswordHelps=${r.noPasswordHelps}): ${r.reason}"
        } + " in $ms ms")
    }
}
