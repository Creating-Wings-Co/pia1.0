// Turns help line numbers on the page into links: a phone number opens the
// dialer with the number filled in, and a text line opens a message with its
// keyword. The person always places the call or sends the text themselves.
//
// Works on text that is already on the page and only ever adds <a> elements
// around it, so it never parses message text as HTML.
(function () {
    // Pia's replies, the safety notice, and the hotline under the message box.
    // Not the user's own messages, which may mention someone else's number.
    const LINKED_AREAS = '.message.assistant, .escalation-notice, .input-footer-note';

    const EMERGENCY_NUMBERS = ['911', '988', '211'];
    // Text lines and the word each one expects
    const TEXT_LINES = { '88788': 'START', '741741': 'HOME' };

    const SEP = '[-.\\s\\u2010-\\u2013]';
    const NUMBER = new RegExp(
        // 1-800-799-7233, (800) 799-7233, 1-800-799-SAFE (7233)
        `(?:\\+?1${SEP})?(?:\\([2-9]\\d{2}\\)\\s?|[2-9]\\d{2}${SEP})[2-9]\\d{2}${SEP}(?:\\d{4}|[A-Z]{4}(?:\\s\\(\\d{4}\\))?)` +
        `|${[...EMERGENCY_NUMBERS, ...Object.keys(TEXT_LINES)].join('|')}`,
        'g'
    );
    // Pia also talks about money: skip $988, 1,988, 98.8%, "211 dollars", "Form 911"
    const NOT_A_NUMBER_BEFORE = /(?:[\w$€£₹#§+/-]|\d[.,]|[$€£₹]\s|\b(?:section|form|publication|pub\.?)\s)$/i;
    const NOT_A_NUMBER_AFTER = /^(?:[\w/%-]|[.,]\d|\s?(?:dollars|bucks|cents|percent)\b)/i;

    const KEYPAD = { ABC: 2, DEF: 3, GHI: 4, JKL: 5, MNO: 6, PQRS: 7, TUV: 8, WXYZ: 9 };

    function hrefFor(number) {
        if (TEXT_LINES[number]) {
            // "?&body=" is the form both iPhone and Android accept
            return `sms:${number}?&body=${TEXT_LINES[number]}`;
        }
        if (EMERGENCY_NUMBERS.includes(number)) return `tel:${number}`;
        const digits = number
            .replace(/\s\(\d{4}\)$/, '') // the digits repeated after a word
            .replace(/[A-Z]/g, c => KEYPAD[Object.keys(KEYPAD).find(k => k.includes(c))])
            .replace(/\D/g, '');
        return `tel:+1${digits.slice(-10)}`;
    }

    function findPhoneLinks(text) {
        return [...text.matchAll(NUMBER)]
            .map(m => ({ start: m.index, end: m.index + m[0].length, text: m[0] }))
            .filter(m => !NOT_A_NUMBER_BEFORE.test(text.slice(0, m.start))
                && !NOT_A_NUMBER_AFTER.test(text.slice(m.end)))
            .map(m => ({ ...m, href: hrefFor(m.text) }));
    }

    function linkTextNode(node) {
        if (!node.parentElement || node.parentElement.closest('a, script, style')) return;
        const text = node.nodeValue;
        const links = findPhoneLinks(text);
        if (links.length === 0) return;

        const pieces = document.createDocumentFragment();
        let position = 0;
        for (const link of links) {
            const a = document.createElement('a');
            a.className = 'phone-link';
            a.href = link.href;
            a.textContent = link.text;
            pieces.append(text.slice(position, link.start), a);
            position = link.end;
        }
        pieces.append(text.slice(position));
        node.replaceWith(pieces);
    }

    function linkPhoneNumbers(root) {
        if (root.nodeType === Node.TEXT_NODE) return linkTextNode(root);
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const nodes = [];
        while (walker.nextNode()) nodes.push(walker.currentNode);
        nodes.forEach(linkTextNode);
    }

    function start() {
        document.querySelectorAll(LINKED_AREAS).forEach(linkPhoneNumbers);
        // Replies stream in and are redrawn as they grow
        new MutationObserver(mutations => {
            for (const node of mutations.flatMap(m => [...m.addedNodes])) {
                const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
                if (!element) continue;
                if (element.closest(LINKED_AREAS)) linkPhoneNumbers(node);
                else if (element === node) node.querySelectorAll(LINKED_AREAS).forEach(linkPhoneNumbers);
            }
        }).observe(document.body, { childList: true, subtree: true });
    }

    if (typeof module !== 'undefined') module.exports = { findPhoneLinks };
    else start(); // loaded with defer, so the page is ready
})();
