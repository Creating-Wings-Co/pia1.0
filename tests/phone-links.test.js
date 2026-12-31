// Run with: node --test tests/phone-links.test.js
const test = require('node:test');
const assert = require('node:assert');
const { findPhoneLinks } = require('../static/phone-links.js');

const links = text => findPhoneLinks(text).map(l => [l.text, l.href]);

test('help lines open the dialer', () => {
    assert.deepStrictEqual(links('Call 911 now, 988 for a crisis, or 211.'), [
        ['911', 'tel:911'], ['988', 'tel:988'], ['211', 'tel:211'],
    ]);
    for (const number of ['1-800-799-7233', '800-799-7233', '(800) 799-7233', '+1 800 799 7233',
        '1.800.799.7233', '1\u2011800\u2011799\u20117233', '1-800-799-SAFE', '1-800-799-SAFE (7233)']) {
        assert.deepStrictEqual(links(`Call ${number}.`), [[number, 'tel:+18007997233']], number);
    }
});

test('text lines open a message with their keyword', () => {
    assert.deepStrictEqual(links('text START to 88788 or HOME to 741741'), [
        ['88788', 'sms:88788?&body=START'], ['741741', 'sms:741741?&body=HOME'],
    ]);
});

test('money, dates and other numbers are left alone', () => {
    for (const text of ['$988', '$ 988', '$1,988', '988.50', '988,000', '911 dollars', '211%', '9/11',
        'Form 911', 'Section 211', '1988', '9110', '$88,788', '887881', '2025-2026', '401-500 people',
        '1234-800-799-7233', '800-799-72334']) {
        assert.deepStrictEqual(links(text), [], text);
    }
});
