'use strict';

const assert = require('node:assert/strict');
const RealtimeTranscription = require('../app/static/js/realtime-transcription.js');
const RealtimeTranslation = require('../app/static/js/realtime-translation.js');

async function testFlushWaitsForItsOwnCommittedItem() {
    const client = new RealtimeTranscription();
    client.dc = { readyState: 'open', send() {} };

    // 先有一个 VAD commit 在飞，再点击停止会议。
    client._vadSpeechActive = true;
    assert.equal(client._commitAudioTurn('client_vad'), true);
    client._vadSpeechActive = true;
    let resolved = false;
    const flush = client.flushAndWait(1000).then(() => { resolved = true; });

    client._handleMessage({
        data: JSON.stringify({ type: 'input_audio_buffer.committed', item_id: 'old-item' })
    });
    client._handleMessage({
        data: JSON.stringify({
            type: 'conversation.item.input_audio_transcription.completed',
            item_id: 'old-item',
            transcript: '上一句'
        })
    });
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(resolved, false, '旧 item completion 不应解锁停止排空');

    client._handleMessage({
        data: JSON.stringify({ type: 'input_audio_buffer.committed', item_id: 'final-item' })
    });
    client._handleMessage({
        data: JSON.stringify({
            type: 'conversation.item.input_audio_transcription.completed',
            item_id: 'final-item',
            transcript: '最后一句'
        })
    });
    await flush;
    assert.equal(resolved, true);
}

function testTranslationKeepsDistinctSameTextItems() {
    const completed = [];
    const client = new RealtimeTranslation({
        targetLanguage: 'en',
        onOutputDone: value => completed.push(value)
    });
    client._finalizeTranscriptStream('output', { item_id: 'one', transcript: 'OK' });
    client._finalizeTranscriptStream('output', { item_id: 'two', transcript: 'OK' });
    assert.deepEqual(completed.map(value => value.itemId), ['one', 'two']);
}

(async () => {
    await testFlushWaitsForItsOwnCommittedItem();
    testTranslationKeepsDistinctSameTextItems();
    console.log('realtime client tests: ok');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
