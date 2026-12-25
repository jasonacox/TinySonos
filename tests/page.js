// Runs web/app.js with a simple stand-in for the browser, and checks what it sends and shows.
'use strict';
const assert = require('assert'), fs = require('fs'), path = require('path'), vm = require('vm');

const wait = ms => new Promise(done => setTimeout(done, ms || 0));

function open(answers) {
    const elements = {}, listeners = {}, posts = [], gets = [];
    const element = id => {
        const classes = new Set();
        return {
            id: id, hidden: false, innerHTML: '', textContent: '', value: '', max: 100, dataset: {}, children: [], style: {setProperty() {}, removeProperty() {}}, listeners: {},
            classList: {add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name),
                        toggle: (name, on) => { if (on) classes.add(name); else classes.delete(name); }},
            addEventListener(name, action) { this.listeners[name] = action; }, setAttribute() {}, contains: () => false,
            querySelectorAll: () => [], focus() {}, blur() {}, insertAdjacentHTML() {}, scrollIntoView() {}
        };
    };
    const page = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');
    const $ = id => {
        if (!elements[id]) {
            // Only what is in the page or in the sheet exists
            if (page.indexOf(`id="${id}"`) < 0 && !(elements['sheet-body'] || {innerHTML: ''}).innerHTML.includes(`id="${id}"`)) return null;
            elements[id] = element(id);
            if (id === 'toast') { elements[id].firstElementChild = element(); elements[id].lastElementChild = element(); }
        }
        return elements[id];
    };
    $('sheet').hidden = $('pin').hidden = $('wall').hidden = true;
    const sandbox = {
        console: {error() {}, log() {}}, setTimeout, clearTimeout, setInterval() {}, location: {}, document: {
            getElementById: $, hidden: false, documentElement: {style: {setProperty() {}, removeProperty() {}}},
            addEventListener: (name, action) => { listeners[name] = action; }, createElement: () => element(), querySelectorAll: () => []
        },
        EventSource: function () { this.addEventListener = () => {}; },
        Image: function () {},
        fetch(url, options) {
            const post = options && options.method === 'POST';
            if (post) posts.push({url: url, headers: options.headers, data: JSON.parse(options.body)}); else gets.push(url);
            return Promise.resolve(answers(url, post ? posts[posts.length - 1] : null)).then(answer => ({json: () => answer}));
        }
    };
    sandbox.window = sandbox;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8'), sandbox);
    const tap = (id, data) => {
        const button = {id: id || '', dataset: data || {}, tagName: 'BUTTON'};
        button.closest = () => button;
        listeners.click({target: button});
        return wait(5);
    };
    return {$, posts, gets, tap, sheet: () => $('sheet').hidden ? '' : $('sheet-body').innerHTML,
            message: () => $('toast').firstElementChild.textContent, busy: () => $('sheet-body').classList.contains('busy'),
            submit: name => { $('name').value = name; $('name-form').listeners.submit({preventDefault() {}}); return wait(5); },
            enter: async digits => { for (const digit of digits) await tap('', {digit: digit}); await tap('pin-ok'); }};
}

// A server with two playlists, that wants a PIN if one is given
function server(options) {
    const songs = [{title: 'One', path: '/1.mp3', skey: 'a', known: true}, {title: 'Two <b>', path: '/2.mp3', skey: 'b', known: true}];
    return (url, post) => {
        if (post && options.late) { const late = options.late; return wait(late).then(() => server(Object.assign({}, options, {late: 0}))(url, post)); }
        if (post && options.pin && post.headers['X-TinySonos-PIN'] !== options.pin) return {Error: post.headers['X-TinySonos-PIN'] ? 'Wrong PIN' : 'Enter the PIN', pin: true};
        if (post && options.error) return {Error: options.error};
        if (post) return {Response: 'OK', file: 'Mine.m3u8', added: 1, undo: 7};
        if (url === '/albumlist/') return wait(options.slowLibrary).then(() => [{key: 1, title: 'Album', artist: 'Artist'}]);
        if (url === '/albums/recent') return [];
        if (url === '/playlists/status') return {editing: options.editing !== false, problem: options.editing === false ? 'No volume.' : '', pin: !!options.pin,
            playlists: [{file: options.name || 'Mine.m3u8', editable: options.editing !== false}, {file: 'Theirs.m3u', editable: false}]};
        if (url.indexOf('/playlists/show/') === 0) return options.gone ? {Error: 'gone'} : {rev: 'r1', editable: options.editing !== false && url.indexOf('Theirs') < 0, songs: songs};
        if (url === '/queue') return [{qid: 5, title: 'Queued', length: 60}, {qid: 6, title: 'Next', length: 60}];
        if (url === '/speakers' || url === '/current' || url === '/playing' || url === '/state' || url === '/stats' || url === '/library') return {};
        return {Response: 'OK'};
    };
}

const tests = {
    async 'a song is moved and removed with the version that was seen'() {
        const page = open(server({}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('', {listed: '1'});
        await page.tap('', {arrange: 'up', index: '1'});
        await page.tap('', {arrange: 'remove', index: '0'});
        assert.deepStrictEqual(page.posts.map(post => [post.url, post.data]), [
            ['/playlists/move', {file: 'Mine.m3u8', rev: 'r1', index: 1, to: 0}], ['/playlists/remove', {file: 'Mine.m3u8', rev: 'r1', index: 0}]]);
        assert.strictEqual(page.posts[0].headers['Content-Type'], 'application/json');
        page.$('toast').lastElementChild.onclick();
        assert.deepStrictEqual(page.posts[2].data, {id: 7});
    },
    async 'one queued song and the whole queue are named differently'() {
        const page = open(server({}));
        await wait(20);
        await page.tap('', {tab: 'queue'});
        await page.tap('', {queued: '5'});
        assert.ok(page.sheet().includes('data-collect="{&quot;queued&quot;:5}"'));
        await page.tap('', {collect: '{"queued":5}', name: 'Queued'});
        assert.ok(page.sheet().includes('data-into="Mine.m3u8"') && !page.sheet().includes('data-into="Theirs.m3u"'));
        await page.tap('', {into: 'Mine.m3u8'});
        await page.tap('save-queue');
        await page.submit('Q');
        assert.deepStrictEqual(page.posts.map(post => post.data), [{file: 'Mine.m3u8', add: {queued: 5}}, {name: 'Q', add: {queue: true}}]);
        assert.strictEqual(page.sheet(), '');
    },
    async 'names can not add markup'() {
        const page = open(server({name: '"><img src=x>\'.m3u8'}));
        await wait(20);
        assert.ok(page.$('library').innerHTML.includes('data-playlist="&quot;&gt;&lt;img src=x&gt;&#39;.m3u8"'));
        await page.tap('', {playlist: 'Mine.m3u8'});
        assert.ok(page.sheet().includes('Two &lt;b&gt;'));
        await page.tap('', {collect: '{"song":"a"}', name: '<i>'});
        assert.ok(!/<img|<i>/.test(page.$('library').innerHTML + page.sheet()));
    },
    async 'the PIN is asked, corrected and then remembered'() {
        const page = open(server({pin: '2468'}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('delete-playlist');
        assert.strictEqual(page.$('pin').hidden, false);
        await page.enter('1111');
        assert.strictEqual(page.$('pin-text').textContent, 'Wrong PIN');
        await page.enter('2468');
        assert.strictEqual(page.$('pin').hidden, true);
        assert.deepStrictEqual(page.posts.map(post => post.headers['X-TinySonos-PIN']), ['', '1111', '2468']);
        assert.strictEqual(page.message(), 'Deleted Mine');
        page.$('toast').lastElementChild.onclick();
        assert.strictEqual(page.posts[3].headers['X-TinySonos-PIN'], '2468');
    },
    async 'cancelling the PIN changes nothing and leaves the sheet usable'() {
        const page = open(server({pin: '2468'}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('delete-playlist');
        await page.tap('pin-cancel');
        assert.strictEqual(page.posts.length, 1);
        assert.ok(page.sheet().includes('delete-playlist') && !page.busy());
    },
    async 'two changes that wait for the PIN are both done'() {
        const page = open(server({pin: '2468', late: 20}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('delete-playlist');
        await page.tap('', {close: ''});
        await page.tap('new-playlist');
        await page.submit('Second');
        await wait(50);
        await page.enter('2468');
        await wait(60);
        const done = page.posts.filter(post => post.headers['X-TinySonos-PIN'] === '2468').map(post => post.url);
        assert.deepStrictEqual(done, ['/playlists/delete', '/playlists/new']);
        assert.ok(!page.busy());
    },
    async 'a late answer does not touch another sheet'() {
        const page = open(server({late: 40}));
        await wait(20);
        await page.tap('', {collect: '{"song":"a"}', name: 'One'});
        await page.tap('', {into: 'Mine.m3u8'});
        assert.ok(page.busy());
        await page.tap('', {playlist: 'Theirs.m3u'});
        assert.ok(!page.busy());
        await wait(60);
        assert.ok(page.sheet().includes('Theirs'));
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('', {listed: '0'});
        await page.tap('', {arrange: 'down', index: '0'});
        await page.tap('', {close: ''});
        await wait(60);
        assert.strictEqual(page.sheet(), '');
    },
    async 'the reason of a refused change stays in view'() {
        const page = open(server({error: 'This playlist is no longer there'}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        await page.tap('', {listed: '0'});
        await page.tap('', {arrange: 'down', index: '0'});
        assert.strictEqual(page.message(), 'This playlist is no longer there');
        assert.ok(!page.busy());
    },
    async 'the queue gets its button when the playlists are loaded'() {
        const page = open(server({slowLibrary: 40}));
        await page.tap('', {tab: 'queue'});
        await wait(10);
        assert.ok(page.$('queue').innerHTML.includes('Clear') && !page.$('queue').innerHTML.includes('save-queue'));
        await wait(80);
        assert.ok(page.$('queue').innerHTML.includes('save-queue'));
    },
    async 'nothing is offered that can not be saved'() {
        const page = open(server({editing: false}));
        await wait(20);
        await page.tap('', {playlist: 'Mine.m3u8'});
        const html = page.$('library').innerHTML + page.sheet();
        assert.ok(!/new-playlist|data-collect|rename-playlist|delete-playlist/.test(html));
        await page.tap('open-more');
        assert.ok(page.sheet().includes('No volume.'));
    }
};

(async () => {
    let failed = 0;
    for (const name of Object.keys(tests)) {
        try { await tests[name](); } catch (error) { failed++; console.log('FAILED: ' + name + '\n' + error.stack); }
    }
    console.log(`${Object.keys(tests).length - failed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
})();
