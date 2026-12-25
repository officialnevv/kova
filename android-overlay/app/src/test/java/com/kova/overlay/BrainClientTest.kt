package com.kova.overlay

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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
