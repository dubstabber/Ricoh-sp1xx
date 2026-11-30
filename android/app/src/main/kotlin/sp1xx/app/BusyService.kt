package sp1xx.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.IBinder

/**
 * Runs while a print job or scan is in progress, so that Android neither
 * freezes nor kills the app when it goes to the background mid-page.
 */
class BusyService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL, getString(R.string.notification_channel), NotificationManager.IMPORTANCE_LOW))
        val open = android.app.PendingIntent.getActivity(this, 0,
            Intent(this, MainActivity::class.java), android.app.PendingIntent.FLAG_IMMUTABLE)
        val n = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.stat_sys_upload)
            .setContentTitle(intent?.getStringExtra(EXTRA_TEXT) ?: getString(R.string.working))
            .setContentIntent(open)
            .setOngoing(true)
            .build()
        // always go foreground first: stopping a started service before that kills the app
        startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        foreground = true
        if (!wanted) stopSelf() // the job ended before the service started
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        foreground = false
        super.onDestroy()
    }

    companion object {
        /**
         * Asks once (Android 13+) for permission to show the job notification;
         * jobs run either way.
         */
        fun askToNotify(activity: android.app.Activity) {
            if (android.os.Build.VERSION.SDK_INT < 33) return
            val prefs = activity.getSharedPreferences("app", Context.MODE_PRIVATE)
            if (activity.checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) ==
                android.content.pm.PackageManager.PERMISSION_GRANTED || prefs.getBoolean("askedNotify", false)) return
            prefs.edit().putBoolean("askedNotify", true).apply()
            activity.requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 1)
        }

        private const val CHANNEL = "busy"
        private const val EXTRA_TEXT = "text"
        private var wanted = false     // a job or scan runs (main thread)
        private var foreground = false // startForeground done (main thread)

        fun start(context: Context, text: String) {
            wanted = true
            runCatching {
                context.startForegroundService(Intent(context, BusyService::class.java)
                    .putExtra(EXTRA_TEXT, text))
            }
        }

        fun stop(context: Context) {
            wanted = false
            if (foreground) context.stopService(Intent(context, BusyService::class.java))
        }
    }
}
