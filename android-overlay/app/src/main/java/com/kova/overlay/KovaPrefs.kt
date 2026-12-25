package com.kova.overlay

import android.content.Context

data class SocialApp(
    val packageName: String,
    val displayName: String,
)

object KovaPrefs {
    const val PREFS_NAME = "kova_prefs"
    const val OWN_PACKAGE = "com.kova.overlay"

    private const val KEY_ONBOARDING_DONE = "onboarding_done"
    private const val KEY_SOCIAL_WHITELIST = "social_whitelist"
    private const val KEY_NATURAL_VOICE = "voice_natural_enabled"
    private const val KEY_FOLLOW_UP = "voice_follow_up_enabled"

    val DEFAULT_SOCIAL_APPS: List<SocialApp> = listOf(
        SocialApp("com.whatsapp", "WhatsApp"),
        SocialApp("com.discord", "Discord"),
        SocialApp("com.instagram.android", "Instagram"),
        SocialApp("org.telegram.messenger", "Telegram"),
    )

    val DEFAULT_WHITELIST_PACKAGES: Set<String> =
        DEFAULT_SOCIAL_APPS.mapTo(LinkedHashSet()) { it.packageName }

    private val PACKAGE_TO_APP_NAME: Map<String, String> =
        DEFAULT_SOCIAL_APPS.associate { it.packageName to it.displayName }

    fun appNameForPackage(packageName: String): String =
        PACKAGE_TO_APP_NAME[packageName] ?: packageName

    internal fun isPackageWhitelisted(
        packageName: String?,
        enabledPackages: Set<String>,
        ownPackage: String = OWN_PACKAGE,
    ): Boolean {
        val pkg = packageName?.trim().orEmpty()
        if (pkg.isEmpty() || pkg == ownPackage) return false
        return pkg in enabledPackages
    }

    internal fun togglePackage(
        current: Set<String>,
        packageName: String,
        enabled: Boolean,
    ): Set<String> = if (enabled) current + packageName else current - packageName

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun isOnboardingDone(context: Context): Boolean =
        prefs(context).getBoolean(KEY_ONBOARDING_DONE, false)

    fun setOnboardingDone(context: Context, done: Boolean = true) {
        prefs(context).edit().putBoolean(KEY_ONBOARDING_DONE, done).apply()
    }

    fun getEnabledSocialApps(context: Context): Set<String> {
        val p = prefs(context)
        if (!p.contains(KEY_SOCIAL_WHITELIST)) return DEFAULT_WHITELIST_PACKAGES
        return p.getStringSet(KEY_SOCIAL_WHITELIST, emptySet())?.toSet() ?: emptySet()
    }

    fun setSocialAppEnabled(context: Context, packageName: String, enabled: Boolean): Set<String> {
        val updated = togglePackage(getEnabledSocialApps(context), packageName, enabled)
        prefs(context).edit().putStringSet(KEY_SOCIAL_WHITELIST, updated).apply()
        return updated
    }

    fun isNaturalVoiceEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_NATURAL_VOICE, true)

    fun setNaturalVoiceEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_NATURAL_VOICE, enabled).apply()
    }

    fun isFollowUpEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_FOLLOW_UP, true)

    fun setFollowUpEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_FOLLOW_UP, enabled).apply()
    }
}
