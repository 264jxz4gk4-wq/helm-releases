package com.helm.frame

import android.service.dreams.DreamService

/** The screensaver Android runs when the TV goes idle. */
class FrameDream : DreamService() {
    private var slideshow: SlideshowView? = null

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        isInteractive = false   // any button press wakes the TV, as normal
        isFullscreen = true
        isScreenBright = true
        slideshow = SlideshowView(this).also { setContentView(it) }
    }

    override fun onDreamingStarted() {
        super.onDreamingStarted()
        slideshow?.start()
    }

    override fun onDreamingStopped() {
        slideshow?.stop()
        super.onDreamingStopped()
    }
}
