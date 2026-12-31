// Runs web/app.js with a simple stand-in for the browser, and checks what it sends and shows.
'use strict';
const assert = require('assert'), fs = require('fs'), path = require('path'), vm = require('vm');

const wait = ms => new Promise(done => setTimeout(done, ms || 0));

// Waits of the page are short here. waits has how long they would be.
function open(answers, photo) {
    const waits = [], location = {reloads: 0, reload() { this.reloads++; }};
    const later = (action, ms) => { waits.push(ms); return setTimeout(action, ms === 4000 ? 40 : ms); };
    const ticks = [], styles = {};
    const canvas = {getContext: () => ({drawImage() {}}), toBlob(done, type) { done({type: type, width: this.width, height: this.height, size: 9}); }};
    const elements = {}, listeners = {}, posts = [], gets = [], sent = [];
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
        console: {error() {}, log() {}}, setTimeout: later, clearTimeout, setInterval(action) { ticks.push(action); }, location: location, document: {
            getElementById: $, hidden: false, documentElement: {style: {setProperty(name, value) { styles[name] = value; }, removeProperty() {}}},
            addEventListener: (name, action) => { listeners[name] = action; }, createElement: name => name === 'canvas' ? canvas : element(), querySelectorAll: () => []
        },
        EventSource: function () { this.addEventListener = () => {}; },
        Image: function () {
            Object.assign(this, photo);
            Object.defineProperty(this, 'src', {set: () => setTimeout(photo ? this.onload : this.onerror)});
        },
        addEventListener() {}, URL: {createObjectURL: () => '', revokeObjectURL() {}},
        XMLHttpRequest: function () {
            const headers = {};
            this.upload = {};
            this.open = (method, url) => { this.url = url; };
            this.setRequestHeader = (name, value) => { headers[name] = value; };
            this.abort = () => { this.stopped = true; this.onabort(); };
            this.send = file => {
                sent.push({url: this.url, headers: headers, file: file});
                Promise.resolve(answers(this.url, sent[sent.length - 1])).then(answer => {
                    if (this.stopped) return;
                    if (this.upload.onprogress) this.upload.onprogress({loaded: file.size});
                    if (!answer) return this.onerror();
                    this.responseText = JSON.stringify(answer);
                    this.onload();
                });
            };
        },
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
    const drop = async files => {
        listeners.drop({preventDefault() {}, dataTransfer: {files: files, items: []}});
        await wait(20);
    };
    const pick = async (id, files) => {
        $(id).listeners.change({target: {files: files, value: 'x'}});
        await wait(20);
    };
    Object.defineProperty($('banner'), 'offsetHeight', {get() { return this.hidden ? 0 : 50; }});
    return {styles, waits, location, tick: count => { while (count--) ticks.forEach(action => action()); return wait(5); }, $, posts, gets, sent, drop, pick, tap, sheet: () => $('sheet').hidden ? '' : $('sheet-body').innerHTML,
            message: () => $('toast').firstElementChild.textContent, busy: () => $('sheet-body').classList.contains('busy'),
            submit: name => { $('name').value = name; $('name-form').listeners.submit({preventDefault() {}}); return wait(5); },
            enter: async digits => { for (const digit of digits) await tap('', {digit: digit}); await tap('pin-ok'); }};
}

const file = (name, size, folder) => ({name: name, size: size, webkitRelativePath: folder ? folder + '/' + name : ''});

// A server with two playlists, that wants a PIN if one is given
function server(options) {
    const songs = [{title: 'One', path: '/1.mp3', skey: 'a', known: true}, {title: 'Two <b>', path: '/2.mp3', skey: 'b', known: true}];
    return (url, post) => {
        if (post && options.late) { const late = options.late; return wait(late).then(() => server(Object.assign({}, options, {late: 0}))(url, post)); }
        if (post && options.pin && post.headers['X-TinySonos-PIN'] !== options.pin) return {Error: post.headers['X-TinySonos-PIN'] ? 'Wrong PIN' : 'Enter the PIN', pin: true};
        const upload = /^\/music\/upload\?name=(.*?)&/.exec(url);
        if (upload && options.upload) return options.upload(decodeURIComponent(upload[1]), url);
        if (upload) return {Response: 'OK', result: 'added', path: 'TinySonos/x/' + decodeURIComponent(upload[1])};
        if (url === '/music/status') return {uploads: !!options.uploads, uploads_problem: options.uploads === '' ? 'Mounted :ro.' : '', editing: !!options.uploads, editing_problem: options.uploads === '' ? 'In Plex.' : '', folder: '/_music/TinySonos/', types: ['.mp3', '.flac'], pin: !!options.pin};
        if (url === '/album/1') return {title: 'Album', artist: 'Artist', owncover: true, tracks: {1: {key: 'a', song: 'One', artist: 'Artist', path: [options.mine || '/_music/TinySonos/1.mp3']}}};
        if (post && options.error) return {Error: options.error};
        if (post) return {Response: 'OK', file: 'Mine.m3u8', added: 1, undo: 7};
        if (url === '/albumlist/') return wait(options.slowLibrary).then(() => [{key: 1, title: 'Album', artist: 'Artist'}]);
        if (url === '/albums/recent') return [];
        if (url === '/playlists/status') return {editing: options.editing !== false, problem: options.editing === false ? 'No volume.' : '', pin: !!options.pin,
            playlists: [{file: options.name || 'Mine.m3u8', editable: options.editing !== false}, {file: 'Theirs.m3u', editable: false}]};
        if (url.indexOf('/playlists/show/') === 0) return options.gone ? {Error: 'gone'} : {rev: 'r1', editable: options.editing !== false && url.indexOf('Theirs') < 0, songs: songs};
        if (url === '/stats') return {tinysonos: options.version};
        if (url === '/queue') return [{qid: 5, title: 'Queued', length: 60}, {qid: 6, title: 'Next', length: 60}];
        if (url === '/speakers' || url === '/current' || url === '/playing' || url === '/state' || url === '/library') return {};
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
    async 'a folder is sent song by song, and its cover last'() {
        const page = open(server({uploads: true}));
        await wait(20);
        assert.ok(page.$('library').innerHTML.includes('id="add-music"'));
        await page.tap('add-music');
        await page.pick('pick-folder', [file('b+ #&.mp3', 10, 'A/CD 1'), file('cover.jpg', 5, 'A'), file('notes.txt', 5, 'A'), file('.x.mp3', 5, 'A'), file('c.FLAC', 10, 'A/CD 1')]);
        assert.deepStrictEqual(page.posts.map(post => [post.url, post.data]), [['/music/check', {size: 20}]]);
        assert.deepStrictEqual(page.sent.map(sent => sent.url), ['/music/upload?name=b%2B%20%23%26.mp3&folder=A%2FCD%201', '/music/upload?name=c.FLAC&folder=A%2FCD%201',
            '/music/foldercover?beside=TinySonos%2Fx%2Fb%2B%20%23%26.mp3']);
        assert.strictEqual(page.sent[0].headers['Content-Type'], 'application/octet-stream');
        assert.ok(page.sheet().includes('2 songs added') && page.$('upload-status').hidden);
    },
    async 'songs that are there already are named and can be added anyway'() {
        const results = {'a.mp3': 'same', 'b<.mp3': 'similar', 'c.mp3': 'added'};
        const page = open(server({uploads: true, upload: (name, url) => ({result: url.includes('again') ? 'added' : results[name], path: 'p'})}));
        await wait(20);
        await page.drop([file('a.mp3', 1), file('b<.mp3', 1), file('c.mp3', 1)]);
        assert.ok(/1 song added, 1 already there, 1 perhaps already there/.test(page.sheet()) && page.sheet().includes('b&lt;.mp3'));
        await page.tap('add-similar');
        await wait(20);
        assert.strictEqual(page.sent[3].url, '/music/upload?name=b%3C.mp3&folder=&again=1');
        assert.ok(page.sheet().includes('1 song added<'));
    },
    async 'songs that fail are listed and can be sent again'() {
        let broken = true;
        const page = open(server({uploads: true, upload: name => broken && name !== 'ok.mp3' ? {Error: 'No <space>', file: name === '1.mp3'} : {result: 'added', path: 'p'}}));
        await wait(20);
        await page.drop(['ok.mp3', '1.mp3', '2.mp3', '3.mp3', '4.mp3', '5.mp3'].map(name => file(name, 1)));
        assert.strictEqual(page.sent.length, 5);        // Not the rest, after three in a row that are not about the file
        assert.ok(page.sheet().includes('1 song added, 5 not added') && page.sheet().includes('No &lt;space&gt;'));
        broken = false;
        await page.tap('retry-upload');
        await wait(30);
        assert.ok(page.sheet().includes('5 songs added'));
    },
    async 'an upload can be stopped and goes on while the sheet is closed'() {
        const page = open(server({uploads: true, upload: name => wait(name === 'a.mp3' ? 30 : 500).then(() => ({result: 'added', path: 'p'}))}));
        await wait(20);
        await page.drop([file('a.mp3', 1), file('b.mp3', 1), file('c.mp3', 1)]);
        assert.ok(page.$('upload-status').textContent.includes('1 of 3'));
        await page.tap('', {close: ''});
        await wait(40);
        assert.ok(page.$('upload-status').textContent.includes('2 of 3'));
        await page.tap('upload-status');
        await page.tap('stop-upload');
        await wait(20);
        assert.ok(page.sheet().includes('1 song added, 2 not added') && page.sent.length === 2);
    },
    async 'files that can not be added do not stop the others'() {
        const page = open(server({uploads: true, upload: name => name[0] === 'b' ? {Error: 'This file is empty', file: true} : {result: 'added', path: 'p'}}));
        await wait(20);
        await page.drop(['b1.mp3', 'b2.mp3', 'b3.mp3', 'b4.mp3', 'ok.mp3'].map(name => file(name, 1)));
        assert.ok(page.sheet().includes('1 song added, 4 not added'));
    },
    async 'the next try starts with what was not sent yet'() {
        const page = open(server({uploads: true, upload: name => name[0] === 'b' ? null : {result: 'added', path: 'p'}}));
        await wait(20);
        await page.drop(['b1.mp3', 'b2.mp3', 'b3.mp3', 'ok.mp3'].map(name => file(name, 1)));
        await wait(900);
        assert.ok(page.sheet().includes('4 not added') && !page.sent.some(sent => sent.url.includes('ok.mp3')));
        await page.tap('retry-upload');
        await wait(20);
        assert.strictEqual(page.sent.filter(sent => sent.url.includes('ok.mp3')).length, 1);
    },
    async 'a lost connection is tried again, and Stop ends the wait'() {
        let lost = 1;
        const page = open(server({uploads: true, upload: () => lost-- > 0 ? null : {result: 'added', path: 'p'}}));
        await wait(20);
        await page.drop([file('a.mp3', 1)]);
        assert.ok(page.sheet().includes('Adding music') && page.sent.length === 1 && page.waits.includes(4000));
        await wait(60);
        assert.ok(page.sheet().includes('1 song added') && page.sent.length === 2);
        lost = 9;
        await page.drop([file('b.mp3', 1)]);
        await page.tap('stop-upload');
        assert.ok(page.sheet().includes('1 not added') && !page.sheet().includes('Adding music'));
        await wait(60);
        assert.strictEqual(page.sent.length, 3);
    },
    async 'what is still open stays, also the covers'() {
        let broken = true;
        const page = open(server({uploads: true, upload: (name, url) => name === 'bad.mp3' && broken ? {Error: 'x', file: true}
            : {result: name === 'like.mp3' && !url.includes('again') ? 'similar' : 'added', path: 'TinySonos/A/' + name}}));
        await wait(20);
        await page.pick('pick-folder', [file('bad.mp3', 1, 'A'), file('like.mp3', 1, 'B'), file('cover.jpg', 1, 'A'), file('cover.jpg', 1, 'B')]);
        await page.tap('add-similar');
        await wait(20);
        assert.ok(page.sheet().includes('1 song added, 1 not added') && page.sheet().includes('bad.mp3'));
        broken = false;
        await page.tap('retry-upload');
        await wait(20);
        assert.deepStrictEqual(page.sent.map(sent => sent.url).filter(url => url.includes('foldercover')),
            ['like', 'bad'].map(name => `/music/foldercover?beside=TinySonos%2FA%2F${name}.mp3`));
        assert.ok(page.sheet().includes('1 song added<'));
    },
    async 'an upload keeps the PIN and the page'() {
        let finish;
        const uploaded = new Promise(resolve => { finish = () => resolve({result: 'added', path: 'p'}); });
        const options = {uploads: true, pin: '2468', upload: () => uploaded, version: '1'};
        const page = open(server(options));
        await wait(20);
        await page.drop([file('a.mp3', 1)]);
        await page.enter('2468');
        const kept = () => page.waits.filter(ms => ms === 600000).length, before = kept();
        options.version = '2';
        await page.tick(400);
        assert.ok(page.gets.filter(url => url === '/stats').length > 1 && !page.$('upload-status').hidden);
        assert.strictEqual(page.location.reloads, 0);
        finish();
        await wait(20);
        assert.ok(kept() > before + 1);
        await page.tick(400);
        assert.ok(page.location.reloads > 0);
    },
    async 'a large photo becomes a small cover'() {
        const page = open(server({uploads: true}), {naturalWidth: 4000, naturalHeight: 3000});
        await wait(20);
        await page.tap('', {correct: 'album', key: '1', from: '1'});
        await page.pick('pick-cover', [file('photo.png', 5e6)]);
        assert.deepStrictEqual([page.sent[0].url, page.sent[0].file.width, page.sent[0].file.height], ['/music/cover?album=1', 1333, 1000]);
        const other = open(server({uploads: true}));       // A browser that can not read it
        await wait(20);
        await other.tap('', {correct: 'album', key: '1', from: '1'});
        await other.pick('pick-cover', [file('photo.heic', 5)]);
        assert.strictEqual(other.sent[0].file.name, 'photo.heic');
    },
    async 'the PIN is asked before anything is sent, and again if it expired'() {
        const page = open(server({uploads: true, pin: '2468'}));
        await wait(20);
        await page.drop([file('a.mp3', 1)]);
        assert.strictEqual(page.sent.length, 0);
        await page.enter('2468');
        await wait(20);
        assert.deepStrictEqual(page.sent.map(sent => sent.headers['X-TinySonos-PIN']), ['2468']);
        assert.ok(page.sheet().includes('1 song added'));
        let sent = 0;
        const other = open(server({uploads: true, upload: () => ++sent === 2 ? {Error: 'Enter the PIN', pin: true} : {result: 'added', path: 'p'}}));
        await wait(20);
        await other.drop([file('a.mp3', 1), file('b.mp3', 1), file('c.mp3', 1)]);
        assert.ok(!other.$('pin').hidden);
        await other.enter('2468');
        await wait(30);
        assert.ok(other.sheet().includes('3 songs added'));
    },
    async 'only what was changed is corrected'() {
        const page = open(server({uploads: true}));
        await wait(20);
        await page.tap('', {correct: 'album', key: '1', from: '1'});
        page.$('edit-title').value = 'New ';
        page.$('edit-artist').value = 'Artist';
        page.$('edit-form').listeners.submit({preventDefault() {}});
        await wait(5);
        await page.tap('', {correct: 'song', key: 'a', from: '1'});
        page.$('edit-title').value = '';
        page.$('edit-artist').value = 'Artist';
        page.$('edit-form').listeners.submit({preventDefault() {}});
        await wait(5);
        assert.deepStrictEqual(page.posts.map(post => [post.url, post.data]), [['/music/edit', {album: '1', title: 'New'}], ['/music/edit', {song: 'a', title: ''}]]);
        assert.strictEqual(page.sheet(), '');
    },
    async 'only music that was added here can be deleted'() {
        const page = open(server({uploads: true}));
        await wait(20);
        await page.tap('', {correct: 'album', key: '1', from: '1'});
        assert.ok(page.sheet().includes('original-cover'));
        await page.tap('delete-music');
        assert.strictEqual(page.message(), 'Deleted Album');
        page.$('toast').lastElementChild.onclick();
        assert.deepStrictEqual(page.posts.map(post => [post.url, post.data]), [['/music/delete', {album: '1'}], ['/music/undo', {id: 7}]]);
        const other = open(server({uploads: true, mine: '/_music/own/1.mp3'}));
        await wait(20);
        await other.tap('', {correct: 'album', key: '1', from: '1'});
        assert.ok(other.sheet().includes('edit-title') && !other.sheet().includes('delete-music'));
    },
    async 'without uploads nothing is offered'() {
        const page = open(server({uploads: ''}));
        await wait(20);
        await page.tap('', {song: 'a', name: 'One', detail: '', from: '1'});
        assert.ok(!/add-music|data-correct/.test(page.$('library').innerHTML + page.sheet()));
        await page.drop([file('a.mp3', 1)]);
        assert.strictEqual(page.posts.length + page.sent.length, 0);
        await page.tap('open-more');
        assert.ok(page.sheet().includes('Mounted :ro.') && page.sheet().includes('In Plex.'));
    },
    async 'without a speaker the page says what to do'() {
        let zone = null, found = {}, volume = null, waiting = false;
        const known = server({}), page = open(url => url === '/state' ? {state: 'STOPPED', zone: zone, volume: volume, waiting: waiting} :
            url === '/speakers' ? found : url === '/current' ? (volume === null ? {} : {uri: ''}) : known(url));
        await wait(20);
        const refresh = async () => { await page.tick(30); await wait(20); };
        await page.tick(12);
        await wait(20);
        assert.strictEqual(page.styles['--banner'], '50px');
        const asked = () => page.gets.filter(url => url === '/speakers').length, first = asked();
        await page.tick(24);     // Without this, the rooms are looked up once a minute
        assert.ok(asked() > first);
        assert.ok(!page.$('banner').hidden && /^No speakers found yet/.test(page.$('banner').textContent), page.$('banner').textContent);
        assert.strictEqual(String(page.$('volume').value), '0');
        assert.ok(!/starts/.test(page.$('banner').textContent));
        waiting = true;
        await page.tick(18);
        await wait(20);
        await page.tick(3);
        await wait(20);
        assert.ok(/The music starts when your speaker is found/.test(page.$('banner').textContent), page.$('banner').textContent);
        found = {Kitchen: {ip: '1', state: false, volume: 9}};
        await refresh();
        assert.ok(/choose it in Rooms/.test(page.$('banner').textContent));
        zone = '1'; volume = 20; found.Kitchen.state = true;
        const before = asked();
        await page.tick(3);
        await wait(20);
        assert.strictEqual(page.styles['--banner'], '0px');
        assert.ok(page.$('banner').hidden && page.$('where').innerHTML.includes('Kitchen'));
        assert.strictEqual(page.$('volume').value, 20);
        assert.ok(asked() > before);
        volume = null;      // It is away later on
        await refresh();
        assert.ok(/^The speakers are not answering/.test(page.$('banner').textContent) && page.$('volume').value === 20);
    },
    async 'a late answer does not bring the banner back'() {
        let away = true;
        const known = server({}), page = open(url => url === '/queuedepth' ? wait(40).then(() => ({queuedepth: 0})) :
            url === '/current' ? (away ? {} : {uri: ''}) : known(url));
        await wait(20);
        await page.tick(6);
        away = false;
        await page.tick(3);
        await wait(80);
        assert.ok(page.gets.includes('/queuedepth') && page.$('banner').hidden);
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
