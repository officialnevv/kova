package com.kova.overlay

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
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
    fun parseReplyJsonHandlesSpokenReply() {
        val reply = BrainClient.parseReplyJson("""{"speech":"On it.","subtitle":"Paused Spotify"}""")
        assertEquals("On it.", reply.speech)
        assertEquals("Paused Spotify", reply.subtitle)
    }

    @Test
    fun parseReplyJsonHandlesSilentNullSpeech() {
        val reply = BrainClient.parseReplyJson("""{"speech":null,"subtitle":"Volume set to 40%"}""")
        assertNull(reply.speech)
        assertEquals("Volume set to 40%", reply.subtitle)
    }

    @Test
    fun parseReplyJsonTreatsBlankSpeechAsNull() {
        val reply = BrainClient.parseReplyJson("""{"speech":"   ","subtitle":"Done"}""")
        assertNull(reply.speech)
        assertEquals("Done", reply.subtitle)
    }
}
