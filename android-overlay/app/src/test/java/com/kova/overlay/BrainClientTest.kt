package com.kova.overlay

import android.app.Notification
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BrainClientTest {

    @Test
    fun buildRequestJsonTrimsTextAndSetsPhoneSource() {
        val raw = BrainClient.buildRequestJson("  pause spotify  ")
        val json = JSONObject(raw)
        assertEquals("pause spotify", json.getString("text"))
        assertEquals("phone", json.getString("source"))
    }

    @Test
    fun buildTtsRequestJsonTrimsText() {
        val raw = BrainClient.buildTtsRequestJson("  Hey there  ")
        val json = JSONObject(raw)
        assertEquals("Hey there", json.getString("text"))
    }

    @Test
    fun buildSocialIncomingJsonSerializesFieldsAndNulls() {
        val withHandle = JSONObject(
            BrainClient.buildSocialIncomingJson(
                SocialIncoming(
                    app = "WhatsApp",
                    sender = " Sami ",
                    text = " yo hop on rocket league ",
                    replyHandle = "rh_123",
                    conversation = "Squad Chat",
                ),
            ),
        )
        assertEquals("WhatsApp", withHandle.getString("app"))
        assertEquals("Sami", withHandle.getString("sender"))
        assertEquals("yo hop on rocket league", withHandle.getString("text"))
        assertEquals("rh_123", withHandle.getString("reply_handle"))
        assertEquals("Squad Chat", withHandle.getString("conversation"))

        val withoutOptionals = JSONObject(
            BrainClient.buildSocialIncomingJson(
                SocialIncoming(
                    app = "Discord",
                    sender = "Alex",
                    text = "check this",
                    replyHandle = "   ",
                    conversation = null,
                ),
            ),
        )
        assertTrue(withoutOptionals.isNull("reply_handle"))
        assertTrue(withoutOptionals.isNull("conversation"))
    }

    @Test
    fun buildReplyAckJsonFormatsSuccessAndFailure() {
        val okJson = JSONObject(BrainClient.buildReplyAckJson(ok = true))
        assertTrue(okJson.getBoolean("ok"))
        assertFalse(okJson.has("error"))

        val errJson = JSONObject(BrainClient.buildReplyAckJson(ok = false, error = "  Handle expired  "))
        assertFalse(errJson.getBoolean("ok"))
        assertEquals("Handle expired", errJson.getString("error"))
    }

    @Test
    fun buildPendingNotificationsUrlIncludesTargetQueryParam() {
        assertEquals(
            "http://127.0.0.1:8000/notifications/pending?target=phone",
            BrainClient.buildPendingNotificationsUrl(target = "phone"),
        )
        assertEquals(
            "http://127.0.0.1:8000/notifications/pending",
            BrainClient.buildPendingNotificationsUrl(target = null),
        )
    }

    @Test
    fun parseReplyJsonHandlesSpokenReplyAndImageUrl() {
        val reply = BrainClient.parseReplyJson(
            """{"speech":"Here is your screen.","subtitle":"Captured desktop","image_url":"/media/screen_1.png"}""",
        )
        assertEquals("Here is your screen.", reply.speech)
        assertEquals("Captured desktop", reply.subtitle)
        assertEquals("/media/screen_1.png", reply.imageUrl)
    }

    @Test
    fun parseReplyJsonHandlesSilentNullSpeechAndMissingImageUrl() {
        val reply = BrainClient.parseReplyJson("""{"speech":null,"subtitle":"Volume set to 40%"}""")
        assertNull(reply.speech)
        assertEquals("Volume set to 40%", reply.subtitle)
        assertNull(reply.imageUrl)
    }

    @Test
    fun parseReplyJsonTreatsBlankSpeechAndNullImageAsNull() {
        val reply = BrainClient.parseReplyJson("""{"speech":"   ","subtitle":"Done","image_url":null}""")
        assertNull(reply.speech)
        assertEquals("Done", reply.subtitle)
        assertNull(reply.imageUrl)
    }

    @Test
    fun isValidMediaPathAcceptsOnlySafeMediaPaths() {
        assertTrue(BrainClient.isValidMediaPath("/media/shot_01.png"))
        assertFalse(BrainClient.isValidMediaPath("/media/"))
        assertFalse(BrainClient.isValidMediaPath("/media/../etc/passwd"))
        assertFalse(BrainClient.isValidMediaPath("http://evil.example/media/a.png"))
        assertFalse(BrainClient.isValidMediaPath("/other/a.png"))
    }

    @Test
    fun parseNotificationsJsonHandlesArrayAndWrappedObject() {
        val fromArray = BrainClient.parseNotificationsJson(
            """[{"id":7,"title":"Rocket League","body":"Match found"},{"id":8,"title":"","message":"Download complete"}]""",
        )
        assertEquals(2, fromArray.size)
        assertEquals(PendingNotification(7, "Rocket League", "Match found"), fromArray[0])
        assertEquals(PendingNotification(8, "Kova", "Download complete"), fromArray[1])

        val fromWrapped = BrainClient.parseNotificationsJson(
            """{"notifications":[{"id":12,"title":"Reminder","body":"Send PDF notes"}]}""",
        )
        assertEquals(1, fromWrapped.size)
        assertEquals(PendingNotification(12, "Reminder", "Send PDF notes"), fromWrapped[0])
    }

    @Test
    fun parseNotificationsJsonSkipsMalformedOrEmptyEntries() {
        val parsed = BrainClient.parseNotificationsJson(
            """[{"id":-1,"title":"Bad","body":"Skip"},{"id":3,"title":"","body":""},{"id":4,"title":"Kova","body":"Ready"}]""",
        )
        assertEquals(1, parsed.size)
        assertEquals(PendingNotification(4, "Kova", "Ready"), parsed[0])
    }

    @Test
    fun parsePendingRepliesJsonHandlesArrayWrappedAndSkipsInvalid() {
        val fromWrapped = BrainClient.parsePendingRepliesJson(
            """{"replies":[{"id":5,"reply_handle":"h_abc","text":"I'm getting on now"},{"id":6,"reply_handle":"","text":"bad"},{"id":-1,"reply_handle":"h_x","text":"bad"}]}""",
        )
        assertEquals(1, fromWrapped.size)
        assertEquals(PendingReply(5, "h_abc", "I'm getting on now"), fromWrapped[0])

        val fromArray = BrainClient.parsePendingRepliesJson(
            """[{"id":9,"reply_handle":"h_99","text":"On my way"}]""",
        )
        assertEquals(1, fromArray.size)
        assertEquals(PendingReply(9, "h_99", "On my way"), fromArray[0])
    }

    @Test
    fun parseOverviewJsonParsesTasksFactsAndMemories() {
        val overview = BrainClient.parseOverviewJson(
            """
            {
              "tasks": [
                {"id": 1, "person": "Sami", "source_app": "WhatsApp", "description": "Send PDF notes", "due_at": "9pm", "status": "open"},
                {"id": 2, "person": null, "source_app": null, "description": "Buy gift", "due_at": null, "status": "open"}
              ],
              "facts": [
                {"key": "favorite_game", "value": "Rocket League"}
              ],
              "memories": [
                {"id": 3, "topic": "Sami's birthday", "summary": "Likes mechanical keyboards"}
              ]
            }
            """.trimIndent(),
        )
        assertEquals(2, overview.tasks.size)
        assertEquals(
            OverviewTask(1, "Send PDF notes", "Sami", "WhatsApp", "9pm", "open"),
            overview.tasks[0],
        )
        assertNull(overview.tasks[1].person)
        assertNull(overview.tasks[1].dueAt)

        assertEquals(listOf(OverviewFact("favorite_game", "Rocket League")), overview.facts)
        assertEquals(
            listOf(OverviewMemory(3, "Sami's birthday", "Likes mechanical keyboards")),
            overview.memories,
        )
    }

    @Test
    fun whitelistDefaultsFilteringAndToggleWorkAsExpected() {
        val defaults = KovaPrefs.DEFAULT_WHITELIST_PACKAGES
        assertEquals(
            setOf(
                "com.whatsapp",
                "com.discord",
                "com.instagram.android",
                "org.telegram.messenger",
            ),
            defaults,
        )
        assertTrue(KovaPrefs.isPackageWhitelisted("com.whatsapp", defaults))
        assertTrue(KovaPrefs.isPackageWhitelisted("com.discord", defaults))
        assertFalse(KovaPrefs.isPackageWhitelisted("com.kova.overlay", defaults + "com.kova.overlay"))
        assertFalse(KovaPrefs.isPackageWhitelisted("com.android.systemui", defaults))

        assertEquals("WhatsApp", KovaPrefs.appNameForPackage("com.whatsapp"))
        assertEquals("Telegram", KovaPrefs.appNameForPackage("org.telegram.messenger"))

        val withoutDiscord = KovaPrefs.togglePackage(defaults, "com.discord", enabled = false)
        assertFalse(KovaPrefs.isPackageWhitelisted("com.discord", withoutDiscord))
        assertTrue(KovaPrefs.isPackageWhitelisted("com.whatsapp", withoutDiscord))

        val reEnabled = KovaPrefs.togglePackage(withoutDiscord, "com.discord", enabled = true)
        assertTrue(KovaPrefs.isPackageWhitelisted("com.discord", reEnabled))
    }

    @Test
    fun expiringHandleStorePrunesExpiredAndCapsSize() {
        var now = 1_000L
        val store = ExpiringHandleStore<String>(maxEntries = 3, ttlMs = 1_000L, clock = { now })

        val h1 = store.put("one")
        val h2 = store.put("two")
        val h3 = store.put("three")
        val h4 = store.put("four")

        assertNull(store.get(h1))
        assertEquals("two", store.get(h2))
        assertEquals("three", store.get(h3))
        assertEquals("four", store.get(h4))
        assertEquals(3, store.size())

        now += 1_500L
        assertNull(store.get(h2))
        assertEquals(0, store.size())

        val fresh = store.put("five")
        assertNotNull(store.get(fresh))
        assertEquals("five", store.get(fresh))
    }

    @Test
    fun notificationIgnoreFilterSkipsOngoingAndGroupSummaries() {
        assertTrue(KovaNotificationListener.shouldIgnoreNotification(isOngoing = true, flags = 0))
        assertTrue(KovaNotificationListener.shouldIgnoreNotification(false, Notification.FLAG_ONGOING_EVENT))
        assertTrue(KovaNotificationListener.shouldIgnoreNotification(false, Notification.FLAG_GROUP_SUMMARY))
        assertTrue(KovaNotificationListener.shouldIgnoreNotification(false, Notification.FLAG_FOREGROUND_SERVICE))
        assertFalse(KovaNotificationListener.shouldIgnoreNotification(false, Notification.FLAG_AUTO_CANCEL))
    }

    @Test
    fun isDismissPhraseMatchesOnlyExactStopCommands() {
        assertTrue(AssistActivity.isDismissPhrase("stop"))
        assertTrue(AssistActivity.isDismissPhrase("  That's all! "))
        assertTrue(AssistActivity.isDismissPhrase("Never mind."))
        assertTrue(AssistActivity.isDismissPhrase("done"))
        assertTrue(AssistActivity.isDismissPhrase("cancel"))
        assertFalse(AssistActivity.isDismissPhrase("stop the music"))
        assertFalse(AssistActivity.isDismissPhrase("are we done yet"))
    }
}
