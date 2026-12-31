// Voice for the chat page, in two forms:
//   Microphone: speaking fills the message box; the person checks it and presses Send.
//   Call Pia:   hands-free. Each thing said is sent, and the reply is read out.
// Both send through sendMessage(), so the risk engine and hotline replies apply as
// they do to typed messages.
(() => {
    const MAX_SECONDS = 120;
    const END_OF_TURN_MS = 1400;   // this much quiet after speech means they're done
    const supported = Boolean((window.__PIA_CONFIG__ || {}).voice && window.MediaRecorder && navigator.mediaDevices);

    const $ = id => document.getElementById(id);
    const micButton = $('micButton');
    const callButton = $('callButton');
    const cancelButton = $('voiceCancel');
    const turnButton = $('voiceTurn');
    const statusText = $('voiceStatusText');
    const readAloud = $('readAloud');
    const chatInput = $('chatInput');

    // The one thing voice is doing now: { mode, abort, finish }. Null when idle.
    // Aborting it stops the microphone, drops the audio and ignores late results.
    let active = null;
    let speaking = Promise.resolve();
    let stopSpeaking = () => {};

    const setStatus = text => { statusText.textContent = text; };

    function render() {
        const mode = active && active.mode;
        micButton.classList.toggle('recording', mode === 'message');
        micButton.setAttribute('aria-label', mode === 'message' ? 'Stop recording' : 'Speak your message');
        micButton.hidden = !supported || mode === 'call';
        callButton.hidden = !supported || Boolean(active);
        cancelButton.hidden = !active;
        cancelButton.textContent = mode === 'call' ? 'End call' : 'Cancel';
        turnButton.hidden = mode !== 'call';
        $('readAloudOption').hidden = !supported || mode === 'call';
    }

    function begin(mode) {
        stopSpeaking();
        active = { mode, abort: new AbortController(), finish: () => {} };
        render();
        return active;
    }

    function end(text = '') {
        if (active) active.abort.abort();
        active = null;
        stopSpeaking();
        setStatus(text);
        render();
    }

    async function openMicrophone(session) {
        let stream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({
                audio: { echoCancellation: true, noiseSuppression: true },
            });
        } catch (error) {
            if (session === active) {
                end(error.name === 'NotAllowedError'
                    ? 'The microphone is blocked for this page. You can still type.'
                    : "Couldn't use the microphone. You can still type.");
            }
            return null;
        }
        const close = () => stream.getTracks().forEach(track => track.stop());
        if (session.abort.signal.aborted) {
            close();
            return null;
        }
        session.abort.signal.addEventListener('abort', close);
        return stream;
    }

    // Records until session.finish() is called. Resolves to null if the session was aborted.
    function record(stream, session) {
        const type = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus']
            .find(t => MediaRecorder.isTypeSupported(t)) || 'audio/webm';
        const chunks = [];
        const recorder = new MediaRecorder(stream, { mimeType: type, audioBitsPerSecond: 32000 });
        const stop = () => { if (recorder.state !== 'inactive') recorder.stop(); };
        return new Promise(resolve => {
            recorder.ondataavailable = event => chunks.push(event.data);
            recorder.onstop = () => {
                clearTimeout(limit);
                session.abort.signal.removeEventListener('abort', stop);
                resolve(session.abort.signal.aborted ? null : new Blob(chunks, { type: type.split(';')[0] }));
            };
            const limit = setTimeout(stop, MAX_SECONDS * 1000);
            session.abort.signal.addEventListener('abort', stop);
            session.finish = stop;
            recorder.start();
        });
    }

    async function toText(audio, session) {
        const response = await fetch(`${API_BASE}/api/voice/transcribe`, {
            method: 'POST',
            headers: { 'Content-Type': audio.type, 'X-Pia-User': String(userId), ...authHeaders() },
            body: audio,
            signal: session.abort.signal,
        });
        if (!response.ok) throw new Error(`status ${response.status}`);
        return (await response.json()).text;
    }

    // --- Microphone button ---

    async function speakMessage() {
        const session = begin('message');
        setStatus('Waiting for the microphone…');
        const stream = await openMicrophone(session);
        if (!stream) return;

        const startedAt = Date.now();
        const tick = () => {
            const seconds = Math.floor((Date.now() - startedAt) / 1000);
            setStatus(`Listening ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}. ` +
                `Tap the microphone when you're done. ElevenLabs turns the recording into text; Pia doesn't save it.`);
        };
        tick();
        const timer = setInterval(tick, 1000);
        const audio = await record(stream, session);
        clearInterval(timer);
        if (!audio) return;
        stream.getTracks().forEach(track => track.stop());

        setStatus('Turning your words into text…');
        try {
            const text = await toText(audio, session);
            if (session !== active) return;
            if (text) chatInput.value = [chatInput.value.trim(), text].filter(Boolean).join(' ');
            end(text ? 'Check the words, then press Send.' : "I didn't hear anything. Please try again, or type.");
            chatInput.focus();
        } catch {
            if (session === active) end("Couldn't turn that into text. Please try again, or type.");
        }
    }

    // --- Call Pia ---

    // Watches loudness: tells whether they have spoken, and ends the turn when they go quiet
    function watchForSpeech(meter, session) {
        const samples = new Float32Array(meter.fftSize);
        let background = 0.01;
        let loudFor = 0;
        let lastLoud = 0;
        const watch = { heard: false };
        const timer = setInterval(() => {
            meter.getFloatTimeDomainData(samples);
            const level = Math.sqrt(samples.reduce((sum, x) => sum + x * x, 0) / samples.length);
            const loud = level > Math.max(0.012, background * 3);
            if (!loud) background = background * 0.95 + level * 0.05;
            loudFor = loud ? loudFor + 1 : 0;
            if (loudFor >= 3) watch.heard = true;
            if (loud) lastLoud = Date.now();
            if (watch.heard && Date.now() - lastLoud > END_OF_TURN_MS) session.finish();
        }, 50);
        watch.stop = () => clearInterval(timer);
        return watch;
    }

    async function call() {
        const session = begin('call');
        const live = () => session === active;
        const audio = unlockAudio();

        setStatus('Connecting…');
        const stream = await openMicrophone(session);
        if (!stream) return;
        const meter = audio.createAnalyser();
        audio.createMediaStreamSource(stream).connect(meter);

        let note = `You're talking to Pia, an AI assistant. Anyone nearby can hear the replies. ` +
            `ElevenLabs turns your voice into text; Pia saves the text, not the recording.`;
        while (live()) {
            setStatus(`Listening. ${note}`);
            turnButton.textContent = "I'm done talking";
            turnButton.disabled = false;
            const watch = watchForSpeech(meter, session);
            let tapped = false;
            const recording = record(stream, session);
            session.takeTurn = () => { tapped = true; session.finish(); };
            const words = await recording;
            watch.stop();
            if (!words || !live()) return;
            if (!watch.heard && !tapped) continue; // two silent minutes: drop them and listen again

            turnButton.disabled = true;
            setStatus('Thinking…');
            try {
                const text = await toText(words, session);
                if (!live()) return;
                if (!text) { note = "I didn't catch that. Please say it again."; continue; }
                if (isWaitingForResponse) { note = 'Pia is still answering your typed message. Please say that again.'; continue; }
                const typed = chatInput.value;
                chatInput.value = text;
                const sent = sendMessage();
                chatInput.value = typed; // keep anything they were typing
                await sent;
            } catch {
                if (!live()) return;
                note = "That didn't go through. Please say it again.";
                continue;
            }
            if (!live()) return;
            if (!userId) return end('The call ended because your session ended. Please sign in again.');
            note = '';
            await speaking;
        }
    }

    // --- Pia's voice ---

    let audioContext = null;

    // Phones only allow sound that starts from a tap, so call this from a click
    function unlockAudio() {
        audioContext = audioContext || new AudioContext();
        audioContext.resume();
        return audioContext;
    }

    // Plays the latest reply. Resolves when it ends, is interrupted, or fails (false).
    async function playReply() {
        const abort = new AbortController();
        let source = null;
        stopSpeaking = () => {
            abort.abort();
            if (source) source.stop();
        };
        try {
            const response = await fetch(`${API_BASE}/api/voice/reply`, {
                method: 'POST',
                headers: { 'X-Pia-User': String(userId), ...authHeaders() },
                signal: abort.signal,
            });
            if (!response.ok) throw new Error(`status ${response.status}`);
            const sound = await audioContext.decodeAudioData(await response.arrayBuffer());
            if (abort.signal.aborted) return true;
            await new Promise(resolve => {
                source = audioContext.createBufferSource();
                source.buffer = sound;
                source.connect(audioContext.destination);
                source.onended = resolve;
                source.start();
            });
            return true;
        } catch {
            return abort.signal.aborted;
        }
    }

    window.piaVoice = {
        get inCall() { return Boolean(active) && active.mode === 'call'; },

        // Called by sendMessage() with each finished reply
        replied() {
            const session = active;
            const inCall = this.inCall;
            if (document.hidden || !(inCall || readAloud.checked)) return;
            stopSpeaking();
            if (inCall) {
                setStatus('Pia is talking.');
                turnButton.textContent = 'Interrupt';
                turnButton.disabled = false;
                session.takeTurn = () => stopSpeaking();
            }
            speaking = playReply().then(async played => {
                if (played || session !== active) return;
                setStatus("Couldn't play the reply out loud. It's on the screen.");
                if (inCall) await new Promise(resolve => setTimeout(resolve, 4000));
            });
        },

        messageSent() {
            stopSpeaking();
            if (!active) setStatus('');
        },
    };

    if (supported) {
        render();
        readAloud.checked = false;
        readAloud.addEventListener('change', () => {
            if (readAloud.checked) unlockAudio();
            else stopSpeaking();
            if (!active) setStatus(readAloud.checked ? 'Replies will play out loud. Anyone nearby can hear them.' : '');
        });
        micButton.addEventListener('click', () => (active ? active.finish() : speakMessage()));
        callButton.addEventListener('click', call);
        turnButton.addEventListener('click', () => active && active.takeTurn && active.takeTurn());
        cancelButton.addEventListener('click', () => end());
    }

    // Leaving or hiding the page goes quiet at once and throws any recording away
    function goQuiet() {
        if (active) end(active.mode === 'call' ? 'The call ended because you left the page.' : 'Recording discarded because you left the page.');
        else stopSpeaking();
    }
    document.addEventListener('visibilitychange', () => { if (document.hidden) goQuiet(); });
    window.addEventListener('pagehide', goQuiet);
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;
        if (active) end();
        else stopSpeaking();
    });
})();
