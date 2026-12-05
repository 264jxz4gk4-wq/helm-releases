package com.helm.frame

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Helm changes slideshow settings with:
 *   am broadcast -a com.helm.frame.SETTINGS -n com.helm.frame/.SettingsReceiver
 *      --ei interval 15 --ez shuffle true --es fit fill
 */
class SettingsReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val e = context.getSharedPreferences("frame", Context.MODE_PRIVATE).edit()
        if (intent.hasExtra("interval")) e.putInt("interval", intent.getIntExtra("interval", 15).coerceIn(3, 3600))
        if (intent.hasExtra("shuffle")) e.putBoolean("shuffle", intent.getBooleanExtra("shuffle", true))
        intent.getStringExtra("fit")?.let { if (it == "fit" || it == "fill") e.putString("fit", it) }
        e.apply()
    }
}
