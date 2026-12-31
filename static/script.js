// Global state
let userId = null;
let conversationId = null;
let isWaitingForResponse = false;
let authToken = null;

// API base URL (same host as chat UI in production)
const API_BASE = window.location.origin;

// React SPA (login / edit profile) — resolved at startup from env, /api/config, or host fallback
let FRONTEND_URL = null;

const HOST_FRONTEND_FALLBACK = {
    "chat.creatingwings.org": "https://pia1-0.vercel.app",
};

async function initFrontendUrl() {
    if (window.__PIA_CONFIG__ && window.__PIA_CONFIG__.frontendUrl) {
        FRONTEND_URL = window.__PIA_CONFIG__.frontendUrl;
        return FRONTEND_URL;
    }
    try {
        const res = await fetch(`${API_BASE}/api/config`);
        if (res.ok) {
            const data = await res.json();
            if (data.frontendUrl) {
                FRONTEND_URL = data.frontendUrl.replace(/\/$/, "");
                return FRONTEND_URL;
            }
        }
    } catch (err) {
        console.warn("Could not load /api/config:", err);
    }
    FRONTEND_URL =
        HOST_FRONTEND_FALLBACK[window.location.hostname] || "http://localhost:3000";
    return FRONTEND_URL;
}

function getFrontendUrl() {
    if (FRONTEND_URL) {
        return FRONTEND_URL;
    }
    return (
        (window.__PIA_CONFIG__ && window.__PIA_CONFIG__.frontendUrl) ||
        HOST_FRONTEND_FALLBACK[window.location.hostname] ||
        "http://localhost:3000"
    );
}




// Initialize on page load
document.addEventListener('DOMContentLoaded', async () => {
    await initFrontendUrl();
    startSession();
    
    // Chat input handler
    const chatInput = document.getElementById('chatInput');
    const sendButton = document.getElementById('sendButton');
    
    chatInput.addEventListener('keypress', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !isWaitingForResponse) {
            e.preventDefault();
            sendMessage();
        }
    });
    
    sendButton.addEventListener('click', sendMessage);

    // Risk details drawer toggle & reset button
    const riskDetailsToggle = document.getElementById('riskDetailsToggle');
    const riskDetailsDrawer = document.getElementById('riskDetailsDrawer');
    if (riskDetailsToggle && riskDetailsDrawer) {
        riskDetailsToggle.addEventListener('click', () => {
            const isHidden = riskDetailsDrawer.style.display === 'none';
            riskDetailsDrawer.style.display = isHidden ? 'block' : 'none';
            riskDetailsToggle.innerHTML = isHidden ? '&#9652;' : '&#9662;';
        });
    }

    const riskResetBtn = document.getElementById('riskResetBtn');
    if (riskResetBtn) {
        riskResetBtn.addEventListener('click', async () => {
            if (!userId) return;
            try {
                const res = await fetch(`${API_BASE}/api/risk/${encodeURIComponent(userId)}/reset`, {
                    method: 'POST',
                    headers: authHeaders()
                });
                if (res.ok) {
                    const payload = await res.json();
                    updateRiskStatusBar(payload);
                }
            } catch (err) {
                console.warn('Could not reset risk status:', err);
            }
        });
    }
});

// --- Sign-in ---------------------------------------------------------------
//
// The login site hands this page the user's access token in the URL fragment,
// which browsers never send to a server. To make sure the token belongs to the
// person at this browser, and not to whoever sent them a link, the page only
// accepts one that comes back with the random value it generated itself.

const SIGN_IN_STATE_KEY = 'signInState';
const SIGN_IN_ATTEMPTS_KEY = 'signInAttempts';
const MAX_SIGN_IN_ATTEMPTS = 3;
const GUEST_ID_PREFIX = 'anonymous_';

function authHeaders() {
    return authToken ? { 'Authorization': `Bearer ${authToken}` } : {};
}

function clearSession() {
    authToken = null;
    userId = null;
    conversationId = null;
    localStorage.removeItem('authToken');
    localStorage.removeItem('userId');
}

function isGuestAllowed() {
    return Boolean(
        (window.__PIA_CONFIG__ && window.__PIA_CONFIG__.authOptional) ||
        window.location.hostname === '127.0.0.1' ||
        window.location.hostname === 'localhost'
    );
}

async function startSession() {
    const fragment = new URLSearchParams(window.location.hash.slice(1));
    const token = fragment.get('token');
    const state = fragment.get('state');
    const cameFromLoginSite = new URLSearchParams(window.location.search).has('userId');

    // Drop sign-in details from the address bar and browser history
    if (window.location.hash || window.location.search) {
        window.history.replaceState({}, document.title, window.location.pathname);
    }

    if (token) {
        const expectedState = sessionStorage.getItem(SIGN_IN_STATE_KEY);
        sessionStorage.removeItem(SIGN_IN_STATE_KEY);
        if (!expectedState || state !== expectedState) {
            showSignInPrompt('Please sign in to continue.');
            return;
        }
        clearSession();
        authToken = token;
        localStorage.setItem('authToken', token);
        await loadSignedInUser();
        return;
    }

    if (cameFromLoginSite) {
        // Someone just signed in, possibly to a different account
        clearSession();
        signIn();
        return;
    }

    authToken = localStorage.getItem('authToken');
    if (authToken) {
        await loadSignedInUser();
        return;
    }

    if (isGuestAllowed()) {
        await startGuestSession();
        return;
    }

    clearSession();
    signIn();
}

// Send the user to the login site, which returns a token if they are signed in
function signIn() {
    const attempts = Number(sessionStorage.getItem(SIGN_IN_ATTEMPTS_KEY)) || 0;
    if (attempts >= MAX_SIGN_IN_ATTEMPTS) {
        // Don't bounce between the two sites forever
        showSignInPrompt('We could not sign you in. Please try again.');
        return;
    }
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const state = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    sessionStorage.setItem(SIGN_IN_ATTEMPTS_KEY, String(attempts + 1));
    sessionStorage.setItem(SIGN_IN_STATE_KEY, state);
    window.location.replace(`${getFrontendUrl()}/post-login?chat_state=${state}`);
}

function showSignInPrompt(text) {
    sessionStorage.removeItem(SIGN_IN_ATTEMPTS_KEY);
    const previous = document.getElementById('signInPrompt');
    if (previous) previous.remove();

    const prompt = document.createElement('div');
    prompt.id = 'signInPrompt';
    prompt.className = 'welcome-message';
    const message = document.createElement('p');
    message.textContent = text;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn-send';
    button.textContent = 'Sign in';
    button.addEventListener('click', signIn);
    prompt.append(message, button);
    document.getElementById('chatMessages').appendChild(prompt);
    scrollToBottom();
}

async function loadSignedInUser() {
    let response;
    try {
        response = await fetch(`${API_BASE}/api/user/me`, { headers: authHeaders() });
    } catch (error) {
        console.error('Could not load profile:', error);
        showSignInPrompt('We could not reach Pia. Check your connection and try again.');
        return;
    }

    if (response.status === 401 || response.status === 404) {
        // Token expired, or the account has not finished registering
        clearSession();
        signIn();
        return;
    }
    if (!response.ok) {
        console.error('Could not load profile:', response.status);
        showSignInPrompt('Something went wrong on our side. Please try again in a moment.');
        return;
    }

    sessionStorage.removeItem(SIGN_IN_ATTEMPTS_KEY);
    openChat(await response.json());
}

// Local development only: chat without Auth0
async function startGuestSession() {
    try {
        const storedId = localStorage.getItem('userId') || '';
        let response = null;
        if (storedId.startsWith(GUEST_ID_PREFIX)) {
            response = await fetch(`${API_BASE}/api/user/${encodeURIComponent(storedId)}`);
        }
        if (!response || !response.ok) {
            response = await fetch(`${API_BASE}/api/user/anonymous`, { method: 'POST' });
        }
        if (response.ok) {
            openChat(await response.json());
            return;
        }
    } catch (error) {
        console.error('Could not create dev guest session:', error);
    }
    signIn();
}

function openChat(userData) {
    userId = userData.user_id;
    localStorage.setItem('userId', userId);
    displayUserProfile(userData);
    updateWelcomeMessage(userData.name);
    enableChat();
}

function displayUserProfile(userData) {
    const userProfile = document.getElementById('userProfile');
    const userName = document.getElementById('userName');
    const userEmail = document.getElementById('userEmail');
    const userInitials = document.getElementById('userInitials');
    
    if (!userProfile) {
        console.error('❌ userProfile element not found');
        return;
    }
    if (!userName) {
        console.error('❌ userName element not found');
        return;
    }
    if (!userEmail) {
        console.error('❌ userEmail element not found');
        return;
    }
    if (!userInitials) {
        console.error('❌ userInitials element not found');
        return;
    }
    
    userName.textContent = userData.name || 'User';
    userEmail.textContent = userData.email || '';
    
    // Generate initials from name
    const initials = (userData.name || 'U')
        .split(' ')
        .map(n => n[0])
        .join('')
        .toUpperCase()
        .substring(0, 2);
    userInitials.textContent = initials;
    
    // Use class instead of inline style for better CSS control
    userProfile.style.display = 'flex';
    userProfile.classList.add('show');


    const editProfileUrl = () =>
        `${getFrontendUrl()}/edit-profile`;

    userProfile.onclick = () => {
        window.location.href = editProfileUrl();
    };

    userProfile.onkeydown = (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            window.location.href = editProfileUrl();
        }
    };



    
    console.log('✅ User profile displayed');
}

function updateWelcomeMessage(userName) {
    const welcomeMessage = document.getElementById('welcomeMessage');
    if (welcomeMessage) {
        const name = userName || 'there';
        const greeting = document.createElement('p');
        greeting.textContent = `Hi ${name}! I'm Pia, your financial empowerment assistant from Creating Wings. How can I help you today?`;
        welcomeMessage.replaceChildren(greeting);
        console.log('✅ Welcome message updated');
    } else {
        console.error('❌ welcomeMessage element not found');
    }
}

function enableChat() {
    
    const chatInputContainer = document.getElementById('chatInputContainer');
    const chatInput = document.getElementById('chatInput');
    const sendButton = document.getElementById('sendButton');
    
    if (!chatInputContainer) {
        console.error('❌ chatInputContainer not found!');
        return;
    }
    if (!chatInput) {
        console.error('❌ chatInput not found!');
        return;
    }
    if (!sendButton) {
        console.error('❌ sendButton not found!');
        return;
    }
    
    // Show chat input container
    chatInputContainer.style.display = 'block';
    chatInput.disabled = false;
    sendButton.disabled = false;
    chatInput.focus();
    
    console.log('✅ Chat enabled!');
    
    // Load current risk assessment state and restore conversation memory for this user
    fetchUserRiskStatus(userId);
    loadConversationHistory(userId);
}

async function loadConversationHistory(uid) {
    try {
        const res = await fetch(`${API_BASE}/api/conversation/${encodeURIComponent(uid)}`, { headers: authHeaders() });
        if (!res.ok) return;
        const data = await res.json();
        const history = data.conversation || [];
        if (history.length === 0) return;

        // Avoid duplicating if messages are already rendered
        const existingMessages = document.querySelectorAll('#chatMessages .message');
        if (existingMessages.length > 0) return;

        for (const msg of history) {
            if (msg.role && msg.content) {
                addMessage(msg.role, msg.content);
            }
        }
    } catch (err) {
        console.warn('Could not restore conversation history:', err);
    }
}

async function fetchUserRiskStatus(uid) {
    try {
        const res = await fetch(`${API_BASE}/api/risk/${encodeURIComponent(uid)}`, { headers: authHeaders() });
        if (res.ok) {
            const payload = await res.json();
            updateRiskStatusBar(payload);
        }
    } catch (err) {
        console.warn('Could not load initial risk status:', err);
    }
}

function updateRiskStatusBar(risk) {
    if (!risk) return;
    const bar = document.getElementById('riskStatusBar');
    const badge = document.getElementById('riskLevelBadge');
    const rangeText = document.getElementById('riskRangeText');
    const meterFill = document.getElementById('riskMeterFill');
    const scoreText = document.getElementById('riskScoreText');
    const toggleBtn = document.getElementById('riskDetailsToggle');
    const factorsList = document.getElementById('riskFactorsList');
    const effectiveVal = document.getElementById('riskEffectiveVal');
    const floorLevelVal = document.getElementById('riskFloorLevelVal');
    const rawPointsVal = document.getElementById('riskRawPointsVal');

    if (!bar || !badge || !meterFill || !scoreText) return;

    const levelKey = (risk.level || 'LOW').toLowerCase();
    bar.className = `risk-status-bar level-${levelKey}`;

    // Update 4-stage segmented pill scale (Low | Moderate | High | Critical)
    const steps = bar.querySelectorAll('.scale-step');
    steps.forEach(step => {
        step.classList.toggle('active', step.classList.contains(`step-${levelKey}`));
    });

    const displayScore = typeof risk.display_score === 'number'
        ? Math.round(risk.display_score)
        : (typeof risk.normalized_score === 'number' ? Math.round(risk.normalized_score) : 0);

    const fillWidth = risk.active ? Math.min(100, Math.max(8, displayScore)) : 8;
    meterFill.style.width = `${fillWidth}%`;
    scoreText.textContent = `${displayScore}%`;

    const shortLabels = {
        low: 'Low Risk',
        moderate: 'Moderate Risk',
        high: 'High Risk',
        critical: 'Critical Risk',
    };
    badge.textContent = shortLabels[levelKey] || risk.level_label || 'Low Risk';
    if (toggleBtn) {
        toggleBtn.style.display = risk.active ? 'inline-block' : 'none';
    }

    if (effectiveVal) effectiveVal.textContent = `${displayScore} / 100 (${risk.level_label || risk.level})`;
    if (floorLevelVal) {
        floorLevelVal.textContent = (risk.floor_level_label && !risk.floor_level_label.startsWith('Low'))
            ? `Triggered → ${risk.floor_level_label}`
            : 'Not triggered';
    }
    if (rawPointsVal) {
        rawPointsVal.textContent = `${risk.points || 0} / ${risk.max_points || 131} pts (${risk.normalized_score || 0}%)`;
    }

    if (factorsList) {
        const factors = risk.yes_factors || [];
        if (factors.length === 0) {
            factorsList.innerHTML = '<span class="risk-chip-empty">No elevated risk indicators detected</span>';
        } else {
            factorsList.innerHTML = factors
                .map(f => {
                    const label = f.id.replace(/_/g, ' ');
                    return `<span class="risk-chip tier-${f.tier}" title="${f.description}">${label}</span>`;
                })
                .join('');
        }
    }
}


async function sendMessage() {
    const chatInput = document.getElementById('chatInput');
    const message = chatInput.value.trim();
    
    if (!message || isWaitingForResponse) return;
    if (!userId) {
        showSignInPrompt('Please sign in to continue.');
        return;
    }
    
    // Clear input
    chatInput.value = '';
    window.piaVoice?.messageSent();
    
    // Add user message to chat
    const userMessageId = addMessage('user', message);
    
    // Remove thinking indicator - we'll use streaming instead
    // Disable input while waiting
    isWaitingForResponse = true;
    chatInput.disabled = true;
    document.getElementById('sendButton').disabled = true;
    document.getElementById('micButton').disabled = true;
    
    // Hide escalation notice
    document.getElementById('escalationNotice').style.display = 'none';
    
    // Create assistant message container for streaming
    const assistantMessageId = addMessage('assistant', '', 'streaming');
    const assistantMessageEl = document.getElementById(assistantMessageId);
    
    try {
        const requestBody = {
            user_id: String(userId),
            message: message,
            spoken: Boolean(window.piaVoice?.inCall)
        };
        
        if (conversationId) {
            requestBody.conversation_id = conversationId;
        }
        
        // Use streaming endpoint
        const headers = {
            'Content-Type': 'application/json',
            ...authHeaders()
        };
        
        const response = await fetch(`${API_BASE}/api/chat/stream`, {
            method: 'POST',
            headers: headers,
            body: JSON.stringify(requestBody)
        });
        
        if (!response.ok) {
            if ([401, 403, 404].includes(response.status)) {
                // Signed out or expired: give the message back so it isn't lost
                clearSession();
                removeMessage(assistantMessageId);
                removeMessage(userMessageId);
                chatInput.value = message;
                showSignInPrompt('Your session has ended. Please sign in again to continue.');
                return;
            }
            const errorData = await response.json().catch(() => ({ detail: 'Unknown error' }));
            console.error('Chat error:', errorData);
            throw new Error(errorData.detail || 'Failed to get response');
        }
        
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let fullResponse = '';
        
        while (true) {
            const { done, value } = await reader.read();
            
            if (done) break;
            
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop() || ''; // Keep incomplete line in buffer
            
            for (const line of lines) {
                if (line.startsWith('data: ')) {
                    try {
                        const data = JSON.parse(line.slice(6));
                        
                        if (data.error) {
                            throw new Error('Streaming error occurred');
                        }

                        if (data.risk_assessment) {
                            updateRiskStatusBar(data.risk_assessment);
                        }
                        
                        if (data.chunk) {
                            fullResponse += data.chunk;
                            // Update message with markdown rendering
                            updateStreamingMessage(assistantMessageId, fullResponse);
                        }
                        
                        if (data.done) {
                            // Update conversation ID
                            if (data.conversation_id) {
                                conversationId = data.conversation_id;
                            }
                            
                            // Show escalation notice if needed
                            if (data.escalate) {
                                showEscalationNotice(data.escalation_type);
                            }
                            
                            // Remove streaming class
                            assistantMessageEl.classList.remove('streaming');

                            // Read out on a call, or if the person turned that on
                            window.piaVoice?.replied();
                        }
                    } catch (e) {
                        console.error('Error parsing SSE data:', e);
                    }
                }
            }
        }
        
    } catch (error) {
        console.error('Chat error:', error);
        removeMessage(assistantMessageId);
        addMessage('assistant', 'I apologize, but I encountered an error. Please try again.');
    } finally {
        // Re-enable input
        isWaitingForResponse = false;
        chatInput.disabled = false;
        document.getElementById('sendButton').disabled = false;
        document.getElementById('micButton').disabled = false;
        if (!window.piaVoice?.inCall) chatInput.focus(); // don't pop up a phone's keyboard mid-call
    }
}

function updateStreamingMessage(messageId, content) {
    const messageEl = document.getElementById(messageId);
    if (messageEl) {
        // Render markdown content
        messageEl.innerHTML = renderMarkdown(content);
        scrollToBottom();
    }
}

function renderMarkdown(text) {
    if (!text) return '';
    
    let html = text;
    
    // Escape HTML first: messages are text, never markup
    html = html.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    
    // Headers (must be before other processing)
    html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
    html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
    html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');
    
    // Bold (**text** or __text__)
    html = html.replace(/\*\*([^*]+?)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/__([^_]+?)__/g, '<strong>$1</strong>');
    
    // Process lists - handle bullet points
    const lines = html.split('\n');
    let inList = false;
    let inOrderedList = false;
    const processedLines = [];
    
    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const bulletMatch = line.match(/^[-*]\s+(.+)$/);
        const orderedMatch = line.match(/^\d+\.\s+(.+)$/);
        
        if (bulletMatch) {
            if (!inList) {
                if (inOrderedList) {
                    processedLines.push('</ol>');
                    inOrderedList = false;
                }
                processedLines.push('<ul>');
                inList = true;
            }
            processedLines.push(`<li>${bulletMatch[1]}</li>`);
        } else if (orderedMatch) {
            if (!inOrderedList) {
                if (inList) {
                    processedLines.push('</ul>');
                    inList = false;
                }
                processedLines.push('<ol>');
                inOrderedList = true;
            }
            processedLines.push(`<li>${orderedMatch[1]}</li>`);
        } else {
            if (inList) {
                processedLines.push('</ul>');
                inList = false;
            }
            if (inOrderedList) {
                processedLines.push('</ol>');
                inOrderedList = false;
            }
            processedLines.push(line);
        }
    }
    
    // Close any open lists
    if (inList) processedLines.push('</ul>');
    if (inOrderedList) processedLines.push('</ol>');
    
    html = processedLines.join('\n');
    
    // Split into paragraphs (double newline)
    html = html.split(/\n\n+/).map(para => {
        para = para.trim();
        if (!para) return '';
        
        // Don't wrap headers, lists, or existing paragraphs in <p>
        if (para.match(/^<[hulol]/) || para.startsWith('<p>')) {
            return para;
        }
        
        return `<p>${para}</p>`;
    }).join('');
    
    // Single line breaks within paragraphs
    html = html.replace(/(<p>.*?<\/p>)/gs, (match) => {
        return match.replace(/\n/g, '<br>');
    });
    
    // Clean up
    html = html.replace(/<p><\/p>/g, '');
    html = html.replace(/<p>\s*<\/p>/g, '');
    
    return html;
}

function showEscalationNotice(escalationType) {
    const noticeEl = document.getElementById('escalationNotice');
    const noticeP = noticeEl.querySelector('p');
    
    const messages = {
        'DANGER': '<strong>Immediate Safety Concern</strong><br>Your message has been escalated for immediate safety concerns. Please contact <strong>911</strong> or the <strong>National Suicide Prevention Lifeline at 988</strong> if you need immediate help.',
        'ABUSE': '<strong>Support Available</strong><br>Your message has been escalated. Please contact the <strong>National Domestic Violence Hotline at 1-800-799-7233</strong> for confidential support and resources.',
        'SENSITIVE': '<strong>Expert Support</strong><br>Your question has been escalated to ensure you get the best support. A specialist will contact you shortly.'
    };
    
    noticeP.innerHTML = messages[escalationType] || 'Your question has been escalated to a human expert. They will contact you shortly.';
    noticeEl.style.display = 'block';
}

function addMessage(role, content, className = '') {
    const messagesContainer = document.getElementById('chatMessages');
    const messageDiv = document.createElement('div');
    const messageId = 'msg-' + Date.now() + '-' + Math.random();
    messageDiv.id = messageId;
    messageDiv.className = `message ${role} ${className}`;
    
    messageDiv.innerHTML = renderMarkdown(content);
    
    messagesContainer.appendChild(messageDiv);
    scrollToBottom();
    
    return messageId;
}

function removeMessage(messageId) {
    const message = document.getElementById(messageId);
    if (message) {
        message.remove();
    }
}

function scrollToBottom() {
    const messagesContainer = document.getElementById('chatMessages');
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
}
