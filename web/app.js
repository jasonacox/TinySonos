/*
 TinySonos - touch-first page.

 Live updates arrive as server-sent events; slow polling covers what they miss.
 Written without optional chaining, replaceAll and other recent syntax, so that
 it also runs in the old browsers of kitchen appliances.
*/
'use strict';
(function () {

const $ = id => document.getElementById(id);
const esc = text => String(text === null || text === undefined ? '' : text)
    .replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

const LIBRARY_AGE = 15 * 60;    // Seconds until an open page looks for new music
const PAGE_SIZE = 60;       // Albums or songs added to a list at a time
const VOLUME_STEP = 2;
const EMPTY = {title: '', artist: '', album: '', art: '', position: 0, duration: 0};

// What the page knows
let state = {state: 'STOPPED', repeat: false, shuffle: false, volume: 0, zone: null};
let now = Object.assign({}, EMPTY);
let external = false;       // Something is playing that is not our current song
let otherApp = false;       // ... and it comes from another app
let lastOurs = {};
let rooms = [];
let albums = null, recent = [];     // albums is null until loaded
let playlists = [];         // {file, editable}
let editing = {on: false, problem: ''};      // Whether playlists can be changed here, and why not
let library = {scanning: false, songs: 0, done: 0, total: 0, error: ''};
let music = {uploads: false, uploads_problem: '', editing: false, folder: '', types: []};    // What can be done with the music here
let libraryMoved = 0;       // Time when the list changed by itself
let tab = 'music';
let live = false;           // Server-sent events are connected

// ---------------------------------------------------------------------------
// Drawing helpers
// ---------------------------------------------------------------------------

const SOLID = {
    play: 'M7 4.500v15a1 1 0 0 0 1.500.860l12-7.500a1 1 0 0 0 0-1.720l-12-7.500A1 1 0 0 0 7 4.500z',
    pause: 'M6.500 4h2A1.500 1.500 0 0 1 10 5.500v13A1.500 1.500 0 0 1 8.500 20h-2A1.500 1.500 0 0 1 5 18.500v-13A1.500 1.500 0 0 1 6.500 4zM15.500 4h2A1.500 1.500 0 0 1 19 5.500v13a1.500 1.500 0 0 1-1.500 1.500h-2a1.500 1.500 0 0 1-1.500-1.500v-13A1.500 1.500 0 0 1 15.500 4z',
    next: 'M4 5.500v13a1 1 0 0 0 1.500.800L16 13v5.500a1.500 1.500 0 0 0 3 0v-13a1.500 1.500 0 0 0-3 0V11L5.500 4.700A1 1 0 0 0 4 5.500z',
    prev: 'M20 5.500v13a1 1 0 0 1-1.500.800L8 13v5.500a1.500 1.500 0 0 1-3 0v-13a1.500 1.500 0 0 1 3 0V11l10.500-6.300a1 1 0 0 1 1.500.800z'
};
const LINE = {
    shuffle: 'M3 7h4l10 10h4M3 17h4l3-3M14 10l3-3h4M18 4l3 3-3 3M18 14l3 3-3 3',
    repeat: 'M17 3l4 4-4 4M21 7H8a5 5 0 0 0-5 5M7 21l-4-4 4-4M3 17h13a5 5 0 0 0 5-5',
    speaker: 'M7 3h10a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM12 7.500v.010M12 18a3.500 3.500 0 1 0 0-7 3.500 3.500 0 0 0 0 7z',
    minus: 'M5 12h14', plus: 'M12 5v14M5 12h14', here: 'M4 12h14M13 6l6 6-6 6',
    find: 'M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM20 20l-4-4',
    wall: 'M3 5h18v12H3zM9 21h6',
    close: 'M6 6l12 12M18 6L6 18',
    more: 'M4 7h16M4 12h16M4 17h16',
    up: 'M12 19V6M6 12l6-6 6 6M5 3h14',
    list: 'M4 6h11M4 11h11M4 16h6M17 18a2.500 2.500 0 1 1-2.500-2.500A2.500 2.500 0 0 1 17 18zM17 18V8l4 1.500',
    note: 'M9 18a3 3 0 1 1-3-3 3 3 0 0 1 3 3zM9 18V5l11-2v13M20 16a3 3 0 1 1-3-3 3 3 0 0 1 3 3z'
};
const icon = name => SOLID[name]
    ? `<svg class="solid" viewBox="0 0 24 24" aria-hidden="true"><path d="${SOLID[name]}"/></svg>`
    : `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${LINE[name]}"/></svg>`;

// Covers from the library come through this server, so that app.js may read their colours
const coverUrl = path => {
    const own = /\/album-art\/\d+\.png$/.exec(path || '');
    return own ? own[0] : (path || '');
};
const cover = path => coverUrl(path)
    ? `<img src="${esc(coverUrl(path))}" alt="" loading="lazy">` : icon('note');

// A cover that does not load becomes a note. Image errors do not bubble, so listen on the way down.
document.addEventListener('error', event => {
    if (event.target.tagName === 'IMG') event.target.outerHTML = icon('note');
}, true);

const clockTime = seconds => {
    seconds = Math.max(0, Math.floor(seconds));
    const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60), s = ('0' + seconds % 60).slice(-2);
    return h ? `${h}:${('0' + m).slice(-2)}:${s}` : `${m}:${s}`;
};
const toSeconds = value => {                    // 200, "200", "3:20" or "0:03:20"
    const parts = String(value === null || value === undefined ? '' : value).split(':').map(Number);
    return parts.some(isNaN) ? 0 : parts.reduce((total, part) => total * 60 + part, 0);
};
const fileName = path => {                       // For songs without a title
    const name = String(path || '').split('/').pop().replace(/\.\w+$/, '');
    try { return decodeURIComponent(name); } catch (e) { return name; }
};
const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

// Say what happened. With undo, a button takes it back.
function toast(text, undo) {
    const button = $('toast').lastElementChild;
    $('toast').firstElementChild.textContent = text;
    button.hidden = !undo;
    button.onclick = () => { $('toast').classList.remove('show'); undo(); };
    $('toast').classList.add('show');
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => $('toast').classList.remove('show'), undo ? 7000 : 2600);
}

function fillSlider(slider) {
    slider.style.setProperty('--fill', 100 * slider.value / slider.max + '%');
}

// ---------------------------------------------------------------------------
// Server
// ---------------------------------------------------------------------------

function api(path) {
    const timeout = new Promise((_, reject) => setTimeout(() => reject(new Error('timeout')), 15000));
    return Promise.race([fetch('/' + path).then(response => response.json()), timeout]);
}

// Send a command and say so if it did not reach the server
function send(path) {
    return api(path).then(answer => {
        const error = answer && (answer.Error || (/^Error/.test(answer.Response) && answer.Response));
        if (error) throw new Error(error);
        return answer;
    }).catch(error => {
        console.error(path, error);
        toast('That did not work. Please try again.');
        throw error;
    });
}
const quiet = () => {};     // For send(): the user has been told already

// Send a request that can need the PIN. request gets the PIN and returns a promise of the answer.
let pin = '';
const RETRY = 4000;         // Milliseconds until a song is sent again after the connection was lost
const PIN_TIME = 10 * 60;       // Seconds until it has to be entered again, on a screen that everybody uses
function withPin(request) {
    const used = pin;
    return request(used).then(answer => {
        if (answer.pin) {
            if (pin === used) pin = '';     // Otherwise another one was entered meanwhile
            return (pin ? Promise.resolve() : askPin(used ? answer.Error : '')).then(() => withPin(request));
        }
        if (pin) keepPin();
        return answer;
    });
}

// Change something and say so if it did not work
function changeWith(request) {
    return withPin(used => request(used).catch(error => {
        console.error(error);
        toast('That did not work. Please try again.');
        throw error;
    })).then(answer => {
        if (answer.Error) {
            toast(answer.Error);
            throw new Error(answer.Error);
        }
        return answer;
    });
}
const post = (path, data) => changeWith(used => {
    const request = fetch('/' + path, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-TinySonos-PIN': used},
        body: JSON.stringify(data)
    }).then(response => response.json());
    const timeout = new Promise((_, reject) => setTimeout(() => reject(new Error('timeout')), 15000));
    return Promise.race([request, timeout]);
});
const change = (action, data) => post('playlists/' + action, data);     // Change a playlist

// Returns a request for withPin() that sends a file. Only XMLHttpRequest tells how far it is.
const fileRequest = (path, file, progress) => used => new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('POST', '/' + path);
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    request.setRequestHeader('X-TinySonos-PIN', used);
    if (progress) request.upload.onprogress = event => progress(event.loaded, request);
    request.onload = () => { try { resolve(JSON.parse(request.responseText)); } catch (e) { reject(e); } };
    request.onerror = request.onabort = () => reject(new Error('The connection was interrupted'));
    if (progress) progress(0, request);     // From now on it can be stopped
    request.send(file);
});

function keepPin() {
    clearTimeout(keepPin.timer);
    keepPin.timer = setTimeout(() => { pin = ''; }, PIN_TIME * 1000);
}

let digits = '';
let pinWait = null;     // promise, resolve and reject while the PIN is asked. All changes that need it share it.
function showDigits() {
    $('pin-dots').textContent = '\u2022'.repeat(digits.length);
    $('pin-ok').disabled = digits.length < 4;
}
function askPin(message) {
    if (pinWait) return pinWait.promise;
    digits = '';
    showDigits();
    $('pin-text').textContent = message;
    $('pin').hidden = false;
    $('pin-body').focus();
    pinWait = {};
    pinWait.promise = new Promise((resolve, reject) => { pinWait.resolve = resolve; pinWait.reject = reject; });
    return pinWait.promise;
}
function closePin(ok) {
    if (!pinWait || ok && digits.length < 4) return;
    pin = ok ? digits : '';
    if (ok) keepPin();
    digits = '';
    showDigits();
    $('pin').hidden = true;
    const done = pinWait;
    pinWait = null;
    if (ok) done.resolve(); else done.reject(new Error('cancelled'));
}
function typeDigit(key) {
    digits = key === 'delete' ? digits.slice(0, -1) : (digits + key).slice(0, 12);
    showDigits();
}

let failures = 0;
function reachable(ok) {
    if (ok && failures > 1) { loadState(); loadRooms(); }     // Another room may have been chosen meanwhile
    failures = ok ? 0 : failures + 1;
    if (failures === 0) return showBanner('');
    if (failures < 2) return;
    if (state.zone === null && failures % 5 === 2) loadRooms();
    const waits = state.state === 'PLAYING';
    api('queuedepth').then(() => state.zone !== null ? 'The speakers are not answering. Looking for them\u2026'
        : rooms.length ? `Your speakers are not answering yet. ${waits ? 'The music starts when they do. ' : ''}To play in another room, choose it in Rooms.`
        : `No speakers found yet. Check that they have power and are on the same network as TinySonos.${waits ? ' The music starts when one is found.' : ''}`,
                           () => 'TinySonos is not answering. Trying again\u2026')
        .then(text => { if (failures) showBanner(text); });
}
function showBanner(text) {
    $('banner').textContent = text;
    $('banner').hidden = !text;
    document.documentElement.style.setProperty('--banner', $('banner').offsetHeight + 'px');
}

// ---------------------------------------------------------------------------
// Now playing
// ---------------------------------------------------------------------------

function showNow() {
    const playing = external || state.state === 'PLAYING';
    $('title').textContent = now.title || 'Nothing playing';
    const about = [now.artist, now.album].filter(Boolean).join(' \u00b7 ');
    $('artist').textContent = external && otherApp ? ['From another app', about].filter(Boolean).join(' \u00b7 ') : about;
    if ($('art').dataset.src !== now.art) {
        $('art').dataset.src = now.art;
        $('art').innerHTML = cover(now.art);
        useColours(coverUrl(now.art));
    }
    $('play').innerHTML = icon(playing ? 'pause' : 'play');
    $('play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
    ['shuffle', 'repeat'].forEach(name => $(name).setAttribute('aria-pressed', String(!!state[name])));
    showPosition();
    showWall();
}

let dragging = false, seekTime = 0;      // Position being chosen, and time of the last change
let dragged = null, dragOver = false;    // Song that it is for, and whether that song is over
function showPosition() {
    const known = now.duration > 0, slider = $('seek');
    slider.disabled = !known || external;       // Only our own songs can be moved
    if (dragging && dragged !== now.qid) dragOver = true;       // The finger still holds the previous song
    if (dragging && !dragOver && !slider.disabled) return;      // The finger decides
    dragging = false;
    slider.max = known ? now.duration : 1;
    slider.value = known ? now.position : 0;
    slider.setAttribute('aria-valuetext', clockTime(now.position));
    fillSlider(slider);
    $('elapsed').textContent = now.title ? clockTime(now.position) : '';
    $('remaining').textContent = known ? '-' + clockTime(now.duration - now.position) : '';
}

function showWall() {
    if ($('wall').hidden) return;
    const time = new Date().toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}).replace(/\s?[ap]\.?m\.?/i, '');
    const key = [time, now.title, now.artist, now.art].join('|');
    if ($('wall').dataset.key === key) return;
    $('wall').dataset.key = key;
    $('wall').innerHTML = `<div class="square">${cover(now.art)}</div><div><time>${esc(time)}</time><h2>${esc(now.title)}</h2><p>${esc(now.artist)}</p></div>`;
}

const samePath = (a, b) => {
    try { return decodeURIComponent(a) === decodeURIComponent(b); } catch (e) { return a === b; }
};

// Title of something played by another app: often only in the metadata
function fromMetadata(track) {
    const read = (xml, tag) => { const found = xml.getElementsByTagName(tag)[0]; return found ? found.textContent : ''; };
    const xml = new DOMParser().parseFromString(track.metadata || '<none/>', 'text/xml');
    return {
        title: track.title || read(xml, 'dc:title'),
        artist: track.artist || read(xml, 'dc:creator'),
        album: track.album || read(xml, 'upnp:album'),
        art: track.album_art || ''
    };
}

let mismatches = 0;
function loadNow() {
    return Promise.all([api('playing'), api('current')]).then(([ours, track]) => {
        const answered = 'uri' in track;        // Without a speaker, the server sends a placeholder
        reachable(answered);
        const mismatch = track.state === 'PLAYING' && track.uri && !samePath(track.uri, ours.path || '');
        mismatches = mismatch ? mismatches + 1 : 0;
        // Between two of our songs, Sonos can report the previous one for a moment
        external = mismatch && (!ours.path || state.state !== 'PLAYING' || mismatches > 1);
        const position = {position: toSeconds(track.position), duration: toSeconds(track.duration)};
        // Right after a change, Sonos can still report the old position
        if (settling(seekTime) && ours.path && !mismatch) position.position = now.position;
        // A file from our media server is ours, also when the queue has ended and the server forgot it
        otherApp = external && !/^https?:\/\/[^/]+:54000\//.test(track.uri);
        if (ours.path) lastOurs = ours;
        if (external && !otherApp) ours = samePath(track.uri, lastOurs.path || '') ? lastOurs : {path: track.uri};
        if (otherApp) now = Object.assign(fromMetadata(track), position);
        else if (ours.path) {
            now = Object.assign({title: ours.title || fileName(ours.path), artist: ours.artist || '', album: ours.album || '',
                                 art: ours.album_art || '', qid: ours.qid}, answered && (!mismatch || external) ? position : {position: 0, duration: toSeconds(ours.length)});
        } else now = Object.assign({}, EMPTY);
        showNow();
    }).catch(() => reachable(false));
}

function loadState() {
    return api('state').then(data => {
        const volume = settling(volumeTouched) || data.volume === null ? state.volume : data.volume;   // null without a speaker
        Object.assign(state, data, {volume: volume});
        showNow();
        showVolume();
    }).catch(() => reachable(false));
}

// Take the page's colours from the cover: its most vivid colour, and a dark version of its overall tone
function useColours(url) {
    const root = document.documentElement.style;
    const reset = () => { root.removeProperty('--accent'); root.removeProperty('--deep'); };
    if (!url) return reset();
    const image = new Image();
    image.onerror = reset;
    image.onload = () => {
        if (url !== coverUrl(now.art)) return;  // Another song by now
        try {
            const size = 32, canvas = document.createElement('canvas');
            canvas.width = canvas.height = size;
            const context = canvas.getContext('2d');
            context.drawImage(image, 0, 0, size, size);
            const pixels = context.getImageData(0, 0, size, size).data;     // Refused for covers from elsewhere
            const hues = Array.from({length: 24}, () => ({weight: 0, hue: 0, sat: 0}));
            let red = 0, green = 0, blue = 0;
            for (let i = 0; i < pixels.length; i += 4) {
                red += pixels[i]; green += pixels[i + 1]; blue += pixels[i + 2];
                const [h, s, l] = toHsl(pixels[i], pixels[i + 1], pixels[i + 2]);
                const weight = s * s * (1 - Math.abs(2 * l - 1)), group = hues[Math.floor(h / 15) % 24];
                group.weight += weight; group.hue += h * weight; group.sat += s * weight;
            }
            const best = hues.reduce((a, b) => b.weight > a.weight ? b : a);
            const count = pixels.length / 4, tone = toHsl(red / count, green / count, blue / count);
            const vivid = best.weight > count * 0.004;      // Otherwise the cover is black and white
            const hue = vivid ? best.hue / best.weight : tone[0], sat = vivid ? best.sat / best.weight : 0;
            root.setProperty('--accent', `hsl(${Math.round(hue)}, ${vivid ? Math.round(Math.max(.45, Math.min(.85, sat)) * 100) : 6}%, ${vivid ? 68 : 82}%)`);
            root.setProperty('--deep', `hsl(${Math.round(tone[0])}, ${Math.round(Math.min(.55, tone[1]) * 100)}%, 17%)`);
        } catch (e) { reset(); }
    };
    image.src = url;
}

function toHsl(r, g, b) {
    r /= 255; g /= 255; b /= 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min, l = (max + min) / 2;
    if (!d) return [0, 0, l];
    const h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
    return [h * 60, d / (1 - Math.abs(2 * l - 1)), l];
}

// ---------------------------------------------------------------------------
// Volume
// ---------------------------------------------------------------------------

// Send at most one volume every 200 ms per speaker while a slider moves, and always the last one
const volumeTimers = {};
function sendVolume(path, value) {
    const last = volumeTimers[path];
    if (last) { last.next = value; return; }
    volumeTimers[path] = {next: null};
    api(path + value).catch(() => reachable(false));
    setTimeout(() => {
        const next = volumeTimers[path].next;
        delete volumeTimers[path];
        if (next !== null) sendVolume(path, next);
    }, 200);
}

// Times of the last change here. Updates that arrive right after it can be older, so they wait.
const SETTLE = 1500;
let volumeTouched = 0, roomTouched = 0;
const settling = since => Date.now() - since < SETTLE;

function showVolume() {
    if (!settling(volumeTouched)) drawVolume($('volume'), $('volume-value'), state.volume);
}
function drawVolume(slider, output, value, dragging) {
    // 50 protects against accidents, but do not lie if it is louder. Keep the scale while it moves.
    if (!dragging || value > slider.max) slider.max = Math.max(50, value);
    slider.value = value;
    output.textContent = value;
    fillSlider(slider);
}
function setVolume(value) {
    value = Math.max(0, Math.min(Math.max($('volume').max, state.volume), value));
    volumeTouched = Date.now();
    state.volume = value;
    drawVolume($('volume'), $('volume-value'), value, true);
    sendVolume('volume/', value);
    updateLater();
}
// The volume of all rooms and of each room depend on each other: read both after a change
function updateLater() {
    clearTimeout(updateLater.timer);
    updateLater.timer = setTimeout(() => { loadState(); loadRooms(); }, SETTLE + 200);
}

// Plus and minus start from the real volume, which a room, another screen or the Sonos app may have changed
let steps = 0, reading = false;
function stepVolume(step) {
    if (settling(volumeTouched)) return setVolume(state.volume + step);
    steps += step;
    if (reading) return;
    reading = true;
    api('state').then(data => {
        state.volume = data.volume;
        const wanted = steps;
        steps = 0;
        setVolume(state.volume + wanted);
    }).catch(() => { steps = 0; toast('That did not work. Please try again.'); })
        .then(() => { reading = false; });
}

// ---------------------------------------------------------------------------
// Music
// ---------------------------------------------------------------------------

let libraryKey = '';
function loadLibrary() {
    // One after the other: the album list makes the server look for new album data
    return api('albumlist/').then(all => Promise.all([all, api('albums/recent'), loadPlaylists(), loadMusicStatus()])).then(([all, latest]) => {
        const key = JSON.stringify([all, latest.map(album => album.key)]);
        if (key === libraryKey) return;     // Nothing new, so do not disturb the list
        libraryKey = key;
        recent = latest.slice(0, 12);
        albums = all.sort((a, b) => String(a.title).localeCompare(String(b.title)));
        if (albums.length) libraryMoved = Date.now();
        songs.for = '';         // Search the new library, if there is a search
        find();
    }).catch(quiet);        // Tried again by the timer below
}

let playlistsKey = '';
function loadPlaylists() {
    return api('playlists/status').then(status => {
        const key = JSON.stringify(status);
        if (key === playlistsKey) return;
        playlistsKey = key;
        playlists = status.playlists.sort((a, b) => a.file.localeCompare(b.file));
        if (editing.on !== status.editing) queueKey = null;     // Draw the queue again, with or without its button
        editing = {on: status.editing, problem: status.problem};
        if (queueKey === null) loadQueue();
        if (!albums) return;        // Drawn together with them
        libraryMoved = Date.now();
        showLibrary();
    }).catch(quiet);
}

// Reading a large music folder for the first time takes a while: say how far it is
function showLibraryStatus(status) {
    library = status;
    const line = $('library-status');
    line.hidden = !status.scanning && !status.error;
    line.textContent = status.error ? status.error + (status.songs ? '. The music that is known stays here.' : '.')
        : status.total ? `Reading your music: ${status.done.toLocaleString()} of ${status.total.toLocaleString()} songs` : 'Looking for music\u2026';
    // Checking a known folder is quick and not worth a message
    if (status.scanning && !status.error && status.total && status.done === status.total) line.hidden = true;
    if (albums && !albums.length) showLibrary();
}
const loadLibraryStatus = () => api('library').then(showLibraryStatus).catch(quiet);

let musicKey = '';
function loadMusicStatus() {
    return api('music/status').then(status => {
        const key = JSON.stringify(status);
        if (key === musicKey) return;
        musicKey = key;
        music = status;
        $('pick-songs').accept = ['audio/*'].concat(music.types).join();
        libraryMoved = Date.now();
        showLibrary();
    }).catch(quiet);
}

const albumTiles = list => list.map(album => `<button data-album="${esc(album.key)}"><div class="square">${cover(album.thumbfile)}</div><b>${esc(album.title)}</b><small>${esc(album.artist)}</small></button>`).join('');
const playlistName = file => file.replace(/\.m3u8?$/i, '');

// Compare text without upper case, accents and punctuation. The server does the same for songs (src/search.py).
const fold = value => {
    const plain = String(value === null || value === undefined ? '' : value)
        .normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    const words = plain.replace(/['\u2019\u2018`.]/g, '')
        .replace(/[\u0000-\u002f\u003a-\u0040\u005b-\u0060\u007b-\u00bf\u2010-\u2027\u3000-\u303f]+/g, ' ').trim();
    return words || plain.trim();       // Some names are only punctuation, like "+"
};

const FEW_SONGS = 6;        // Shown at first, so that the albums stay in view
let songs = {for: '', list: [], total: 0, all: false, failed: false};

// The server searches the songs; albums and playlists are here already
function find() {
    const typed = $('find').value.trim(), wanted = fold(typed);
    $('find-clear').hidden = !$('find').value;
    clearTimeout(find.timer);
    if (!wanted) songs = {for: '', list: [], total: 0, all: false, failed: false};
    const waiting = wanted && (wanted !== songs.for || songs.failed);
    if (waiting) {
        find.timer = setTimeout(() => {
            const done = result => {
                if (fold($('find').value) !== wanted) return;   // Typed on meanwhile
                songs = Object.assign({for: wanted, all: false, failed: false}, result);
                showLibrary();
                $('library').classList.remove('waiting');
                if (songs.failed) find.timer = setTimeout(find, 4000);
            };
            api('search/' + encodeURIComponent(typed)).then(data => done({list: data.songs, total: data.total}))
                .catch(() => done({list: [], total: 0, failed: true}));
        }, songs.failed ? 0 : 250);
    }
    showLibrary();
    // The answer moves the list, so a tap could hit the wrong song. Take none until it is here.
    $('library').classList.toggle('waiting', !!waiting && !songs.failed);
}

const foundSongs = () => {
    const shown = songs.all ? songs.list : songs.list.slice(0, FEW_SONGS);
    return `<div id="found-songs"><h2>Songs</h2>${shown.map(song => `<div class="row"><button class="open" data-song="${esc(song.key)}" data-name="${esc(song.title)}" data-detail="${esc([song.artist, song.album].filter(Boolean).join(' \u00b7 '))}" data-from="${esc(song.albumkey)}"><span class="thumb square">${cover(song.thumbfile)}</span>${text(song.title, [song.artist, song.album, songLength(song)].filter(Boolean).join(' \u00b7 '))}</button><button class="round" data-add="addsong/${esc(encodeURIComponent(song.key))}" data-name="${esc(song.title)}" data-stay aria-label="Add ${esc(song.title)}">${icon('plus')}</button></div>`).join('')}` +
        (shown.length < songs.list.length ? `<button class="chip wide" id="all-songs">Show ${songs.total > songs.list.length ? 'the first ' + songs.list.length : 'all ' + songs.total} songs</button>` : '') +
        (songs.all && songs.total > songs.list.length ? `<p class="empty">There are ${songs.total} songs. Type more to find the others.</p>` : '') + '</div>';
};

let matching = [];      // Albums in the list, of which the first ones are drawn
function showLibrary() {
    const typed = $('find').value.trim(), wanted = fold(typed), words = wanted.split(' ');
    const has = value => { const folded = fold(value); return words.every(word => folded.indexOf(word) >= 0); };
    const lists = playlists.filter(list => has(playlistName(list.file)));
    matching = (albums || []).filter(album => has(`${album.title} ${album.artist}`));
    let html = '';
    const create = editing.on && !wanted && albums !== null;
    if (lists.length || create) html += `<div class="bar lists"><h2>Playlists</h2>${create ? `<button class="chip" id="new-playlist">${icon('plus')}New playlist</button>` : ''}</div>`;
    if (lists.length) html += `<div class="tiles">${lists.map(list => `<button class="tile" data-playlist="${esc(list.file)}">${icon('list')}<span>${esc(playlistName(list.file))}</span></button>`).join('')}</div>`;
    // The first title of the albums has the button for more
    const heading = title => {
        const add = music.uploads && !wanted && html.indexOf('add-music') < 0;
        return add ? `<div class="bar lists"><h2>${title}</h2><button class="chip" id="add-music">${icon('plus')}Add music</button></div>` : `<h2>${title}</h2>`;
    };
    if (!wanted && recent.length && matching.length > recent.length) html += `${heading('Recently added')}<div class="albums">${albumTiles(recent)}</div>`;
    if (songs.list.length) html += foundSongs();        // The previous ones stay until the new ones are here
    if (matching.length) html += `${heading(wanted ? 'Albums' : 'All albums')}<div class="albums" id="all-albums"></div>`;
    if (songs.failed) html += '<p class="empty">The songs could not be searched. Trying again\u2026</p>';
    if (music.uploads && !wanted && albums && !albums.length && !library.scanning) {
        html += '<div class="empty"><b>No music yet</b>Add songs or albums from this device, or put them in the music folder.</div><button class="chip" id="add-music">Add music</button>';
    } else if (!html) {
        html = albums === null || songs.for !== wanted ? `<p class="empty">${wanted ? 'Searching' : 'Loading'}\u2026</p>`
            : wanted ? `<div class="empty"><b>Nothing found</b>No song, album, artist or playlist matches \u201c${esc(typed)}\u201d.</div>`
            : library.scanning ? '' : '<div class="empty"><b>No music yet</b>Put songs or albums in the music folder. They appear here by themselves.</div>';
    }
    const drawn = $('all-albums') ? $('all-albums').children.length : 0, scroll = $('music').scrollTop;
    $('library').innerHTML = html;
    do drawAlbums(); while ($('all-albums') && $('all-albums').children.length < Math.min(drawn, matching.length));
    $('music').scrollTop = scroll;
}

// Large libraries: draw the next part of a list when its end comes near
function drawAlbums() {
    const grid = $('all-albums');
    if (grid && grid.children.length < matching.length) {
        grid.insertAdjacentHTML('beforeend', albumTiles(matching.slice(grid.children.length, grid.children.length + PAGE_SIZE)));
    }
}
function drawSongs() {
    const list = $('queue-list');
    if (list && list.children.length < queue.length) {
        list.insertAdjacentHTML('beforeend', songRows(queue.slice(list.children.length, list.children.length + PAGE_SIZE)));
    }
}

let sheetNumber = 0;        // Changes with every sheet, so that a late answer does not touch another one
function openSheet(html) {
    sheetNumber++;
    $('sheet-body').classList.remove('busy');
    $('sheet-body').innerHTML = html;
    $('sheet').hidden = false;
    $('sheet-body').scrollTop = 0;
    $('sheet-body').focus();
}
const closeSheet = () => { sheetNumber++; $('sheet').hidden = true; };
const sameSheet = () => { const number = sheetNumber; return () => number === sheetNumber; };

const text = (title, detail) => `<div class="text"><b>${esc(title)}</b><small>${esc(detail)}</small></div>`;
const songLength = song => toSeconds(song.length) ? clockTime(toSeconds(song.length)) : '';

// what names the music for a playlist, see songs_for_playlist() in server.py
const addButtons = (path, name, what, more) => `<div class="actions">
    <button class="main" data-add="${esc(path)}?when=now" data-name="${esc(name)}" data-done="Playing">Play now</button>
    <button data-add="${esc(path)}?when=next" data-name="${esc(name)}" data-done="Up next:">Play next</button>
    <button data-add="${esc(path)}" data-name="${esc(name)}">Add to queue</button>
    ${collectButton(what, name)}${more || ''}<button class="full" data-close>Close</button></div>`;
const editButton = (kind, key, album) => music.editing ? `<button data-correct="${kind}" data-key="${esc(key)}" data-from="${esc(album)}">Edit</button>` : '';
const collectButton = (what, name) => editing.on ? `<button data-collect="${esc(JSON.stringify(what))}" data-name="${esc(name)}">Add to playlist</button>` : '';

// What to do with a song from the library
function openSong(song) {
    openSheet(`<h2>${esc(song.name)}</h2><p><small>${esc(song.detail)}</small></p>
        ${addButtons('addsong/' + encodeURIComponent(song.song), song.name, {song: song.song}, `<button data-album="${esc(song.from)}">Open album</button>${editButton('song', song.song, song.from)}`)}`);
}

// What to do with a song that is in the queue
function openQueued(qid) {
    const song = queue.filter(entry => entry.qid === qid)[0];
    if (!song) return;
    const name = song.title || fileName(song.path);
    openSheet(`<h2>${esc(name)}</h2><p><small>${esc([song.artist, song.album].filter(Boolean).join(' \u00b7 '))}</small></p>
        <div class="actions"><button class="main" data-edit="play" data-qid="${qid}">Play now</button>
        <button data-edit="next" data-qid="${qid}">Play next</button>
        <button data-edit="last" data-qid="${qid}">Move to the end</button>
        <button data-edit="remove" data-qid="${qid}">Remove</button>
        ${collectButton({queued: qid}, name)}
        <button class="full" data-close>Close</button></div>`);
}

function openAlbum(key) {
    api('album/' + key).then(album => {
        const songs = Object.keys(album.tracks).sort((a, b) => a - b).map(number => album.tracks[number]);
        openSheet(`<div class="album-head"><div class="square">${cover(album.thumbfile)}</div><div><h2>${esc(album.title)}</h2><p><small>${esc(album.artist)} \u00b7 ${plural(songs.length, 'song')}</small></p></div></div>
            ${addButtons(`albumadd/${key}`, album.title, {album: key}, editButton('album', key, key))}
            ${songs.map(song => `<div class="row"><button class="open" data-song="${esc(song.key)}" data-name="${esc(song.song)}" data-detail="${esc([song.artist || album.artist, album.title].filter(Boolean).join(' \u00b7 '))}" data-from="${esc(key)}">${text(song.song, songLength(song))}</button><button class="round" data-add="addsong/${esc(song.key)}" data-name="${esc(song.song)}" data-stay aria-label="Add ${esc(song.song)}">${icon('plus')}</button></div>`).join('')}`);
    }).catch(() => toast('Could not open this album.'));
}

// ---------------------------------------------------------------------------
// Corrections and deleting
// ---------------------------------------------------------------------------

let correcting = null;      // The album or song in the form: what (names it for the server), name, title, artist

function openEdit(kind, key, albumKey) {
    const here = sameSheet();
    api('album/' + albumKey).then(album => {
        if (!here()) return;
        const all = Object.keys(album.tracks).map(number => album.tracks[number]);
        const songs = kind === 'album' ? all : all.filter(song => song.key === key);
        const title = kind === 'album' ? album.title : songs[0].song, artist = kind === 'album' ? album.artist : songs[0].artist;
        // Only what was added in the page can be deleted, never files that were there before
        const own = music.uploads && songs.every(song => song.path[0].indexOf(music.folder) === 0);
        correcting = {what: {[kind]: key}, name: title, title: title, artist: artist};
        const more = [kind === 'album' && ['choose-cover', 'Choose cover'], kind === 'album' && album.owncover && ['original-cover', 'Original cover'],
            own && ['delete-music', 'Delete ' + kind]].filter(Boolean);
        const field = (id, label, value) => `<label class="field">${label}<input class="name" id="${id}" maxlength="200" autocomplete="off" enterkeyhint="done" value="${esc(value)}"></label>`;
        openSheet(`<form id="edit-form"><h2>Edit ${kind}</h2>${field('edit-title', 'Title', title)}${field('edit-artist', 'Artist', artist)}
            <p class="note"><small>Your files stay as they are. Empty a field to use the name from the file again.</small></p>
            <div class="actions">${more.map(([id, label], i) => `<button type="button" id="${id}"${!i && more.length % 2 ? ' class="full"' : ''}>${label}</button>`).join('')}
            <button type="button" data-close>Cancel</button><button type="submit" class="main">Save</button></div></form>`);
        $('edit-form').addEventListener('submit', event => {
            event.preventDefault();
            const data = {};
            ['title', 'artist'].forEach(name => {
                const typed = $('edit-' + name).value.trim();
                if (typed !== correcting[name]) data[name] = typed;
            });
            if (!Object.keys(data).length) return closeSheet();
            correct('edit', data, `Changed ${title}`);
        });
    }).catch(() => toast('Could not open this album.'));
}
function correct(action, data, done) {
    const here = sameSheet();
    busy(post('music/' + action, Object.assign({}, correcting.what, data)).then(answer => {
        if (here()) closeSheet();
        toast(answer.partly ? 'Only a part could be deleted' : done, answer.undo && (() => post('music/undo', {id: answer.undo}).then(() => toast('It is back')).catch(quiet)));
    }));
}

// Photos are often far larger than a cover on the screen: send a smaller one if this browser can make it
function smallCover(file) {
    const size = 1000;
    return new Promise(resolve => {
        const image = new Image(), url = URL.createObjectURL(file);
        const done = blob => { URL.revokeObjectURL(url); resolve(blob || file); };
        image.onerror = () => done(null);
        image.onload = () => {
            try {
                const scale = Math.min(1, size / Math.min(image.naturalWidth, image.naturalHeight));
                if (scale === 1 && file.size < 1e6) return done(null);
                const canvas = document.createElement('canvas');
                canvas.width = Math.round(image.naturalWidth * scale);
                canvas.height = Math.round(image.naturalHeight * scale);
                canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
                canvas.toBlob(done, 'image/jpeg', .88);
            } catch (e) { done(null); }
        };
        image.src = url;
    });
}
function chooseCover(file) {
    const here = sameSheet(), key = correcting.what.album, name = correcting.name;
    busy(smallCover(file).then(image => changeWith(fileRequest('music/cover?album=' + encodeURIComponent(key), image))).then(() => {
        if (here()) closeSheet();
        toast(`New cover for ${name}`);
    }));
}

// ---------------------------------------------------------------------------
// Adding music
// ---------------------------------------------------------------------------

// Files go to the server one after the other, also while the sheet is closed
let uploading = null;       // Null, or what was sent since the last time that everything was done
const isMusic = name => name[0] !== '.' && music.types.some(type => name.toLowerCase().slice(-type.length) === type);
const isCover = name => /^(cover|folder|front|album|albumart)\.(jpe?g|png)$/i.test(name);     // As in src/library.py
const megabytes = size => (size / 1e6).toFixed(size < 1e7 ? 1 : 0) + ' MB';

// files: list of {file, folder, again}. Folder is where it was on the device, below what was chosen.
// rest: what is still open from the last time, if this continues it
function addMusic(files, rest) {
    const songs = files.filter(item => isMusic(item.file.name)), size = songs.reduce((sum, item) => sum + item.file.size, 0);
    if (!songs.length) return toast('There are no songs that TinySonos can play');
    // Asks for the PIN and looks for space before anything is sent
    post('music/check', {size: size}).then(() => {
        if (!uploading || !uploading.running) uploading = Object.assign({running: false, waiting: [], covers: [], places: {}, size: 0, sent: 0, now: 0, name: '', count: 0, added: 0, same: 0, similar: [], failed: [], inRow: 0, stop: false},
            rest && {covers: uploading.covers, places: uploading.places}, rest);
        uploading.waiting = uploading.waiting.concat(songs);
        uploading.covers = uploading.covers.concat(files.filter(item => isCover(item.file.name)));
        uploading.size += size;
        uploading.count += songs.length;
        if (!uploading.running) sendNext(uploading);
        showUpload();
    }).catch(quiet);
}

function sendNext(job) {
    const item = job.waiting.shift();
    job.running = !!item;
    if (!item) return sendCovers(job);
    job.name = item.file.name;
    job.now = 0;
    showProgress();
    const path = `music/upload?name=${encodeURIComponent(item.file.name)}&folder=${encodeURIComponent(item.folder)}${item.again ? '&again=1' : ''}`;
    const attempt = tries => withPin(fileRequest(path, item.file, (sent, request) => {
        job.now = sent;
        job.request = request;
        if (pin) keepPin();
        showProgress();
    })).catch(error => {
        // The WiFi or the server can be gone for a moment
        if (job.stop || error.message === 'cancelled' || !tries) throw error;
        return new Promise(done => { job.wake = done; setTimeout(done, RETRY); }).then(() => {
            if (job.stop) throw error;
            return attempt(tries - 1);
        });
    });
    attempt(5).then(answer => {
        if (answer.Error) throw Object.assign(new Error(answer.Error), {file: answer.file});
        job.inRow = 0;
        if (answer.result === 'added') {
            job.added++;
            if (!job.places[item.folder]) job.places[item.folder] = answer.path;
        } else if (answer.result === 'similar') job.similar.push(item);
        else job.same++;
    }).catch(error => {
        if (error.message === 'cancelled') job.stop = true;
        if (!error.file) job.inRow++;       // Else only this file can not be added
        job.reason = job.stop ? 'Not sent' : error.message;
        job.failed.push(Object.assign({}, item, {reason: job.reason}));
    }).then(() => {
        if (job.stop || job.inRow > 2) {        // The others would not work either
            // First, so that the next try starts with them
            job.failed = job.waiting.map(other => Object.assign({}, other, {reason: job.stop ? 'Not sent' : job.reason})).concat(job.failed);
            job.waiting = [];
        }
        job.sent += item.file.size;
        job.now = 0;
        showProgress();
        sendNext(job);
    });
}

// The covers that were in the folders, next to a song from there
function sendCovers(job) {
    const place = folder => job.places[folder] || job.places[Object.keys(job.places).filter(other => !folder || other.indexOf(folder + '/') === 0)[0]];
    const covers = job.covers, later = item => { job.covers.push(item); };      // Its songs can still come
    job.covers = [];
    covers.reduce((before, item) => before.then(() => {
        const beside = item.folder && place(item.folder);
        if (!beside || job.stop) return later(item);
        return withPin(fileRequest('music/foldercover?beside=' + encodeURIComponent(beside), item.file)).catch(() => later(item));
    }), Promise.resolve()).then(() => {
        if (job.running) return;        // More was added meanwhile
        const open = $('upload-sheet') && !$('sheet').hidden;
        if (open) showUpload(); else toast(uploadResult(job));
        showProgress();
    });
}

const uploadResult = job => [job.added && `${plural(job.added, 'song')} added`, job.same && `${job.same} already there`,
    job.similar.length && `${job.similar.length} perhaps already there`, job.failed.length && `${job.failed.length} not added`].filter(Boolean).join(', ');

function showProgress() {
    const job = uploading, running = !!job && job.running;
    $('upload-status').hidden = !running;
    if (!running) return;
    const sent = Math.min(job.size, job.sent + job.now), number = job.count - job.waiting.length;
    $('upload-status').textContent = `Adding music: ${number} of ${job.count}`;
    if (!$('upload-bar')) return;
    $('upload-bar').style.width = 100 * sent / job.size + '%';
    $('upload-text').textContent = `Song ${number} of ${job.count}, ${megabytes(sent)} of ${megabytes(job.size)}`;
    $('upload-name').textContent = job.name;
}

function showUpload() {
    const job = uploading, running = !!job && job.running;
    const list = (items, detail) => items.slice(0, 50).map(item => `<div class="row">${text(item.file.name, detail(item))}</div>`).join('') +
        (items.length > 50 ? `<p class="note"><small>And ${items.length - 50} more</small></p>` : '');
    openSheet(`<div id="upload-sheet"><h2>${running ? 'Adding music' : 'Add music'}</h2>${running
        ? `<p class="note" id="upload-text"></p><p><small id="upload-name"></small></p><div class="done-bar"><i id="upload-bar"></i></div>
            <p class="note"><small>Keep this page open until it is done.</small></p>`
        : job ? `<p class="note"><b>${uploadResult(job)}</b></p>` : '<p class="note"><small>Choose songs or a folder with albums from this device.</small></p>'}
        ${!running && job && job.similar.length ? `<h2>Perhaps already there</h2><p class="note"><small>Your music has these songs with the same title, artist, album and length.</small></p>${list(job.similar, item => megabytes(item.file.size))}<button class="chip" id="add-similar">Add anyway</button>` : ''}
        ${!running && job && job.failed.length ? `<h2>Not added</h2>${list(job.failed, item => item.reason)}<button class="chip" id="retry-upload">Try again</button>` : ''}
        <div class="actions"><button${running || job && job.added ? '' : ' class="main"'} id="choose-songs">Choose songs</button>
        ${'webkitdirectory' in $('pick-folder') ? '<button id="choose-folder">Choose folder</button>' : ''}
        ${running ? '<button id="stop-upload">Stop</button>' : ''}<button${running ? '' : ' class="full"'} data-close>Close</button></div></div>`);
    showProgress();
}

// Everything in a file or folder that was dropped on the page
function readEntry(entry, folder) {
    if (entry.isFile) return new Promise((resolve, reject) => entry.file(file => resolve([{file: file, folder: folder}]), reject));
    const reader = entry.createReader(), inside = (folder ? folder + '/' : '') + entry.name;
    const more = found => new Promise((resolve, reject) => reader.readEntries(resolve, reject))
        .then(entries => entries.length ? more(found.concat(entries)) : found);     // It gives 100 at a time
    return more([]).then(entries => Promise.all(entries.map(child => readEntry(child, inside)))).then(joined);
}
const joined = lists => lists.reduce((all, list) => all.concat(list), []);

function picked(event) {
    const files = Array.from(event.target.files).map(file => ({file: file, folder: (file.webkitRelativePath || '').split('/').slice(0, -1).join('/')}));
    event.target.value = '';        // So that the same choice works again
    if (files.length) addMusic(files);
}

// ---------------------------------------------------------------------------
// Playlists
// ---------------------------------------------------------------------------

const LISTED = 200;         // Songs of a playlist that are shown at first
let opened = null;          // The playlist in the sheet: file, editable, rev, songs, all
let collecting = null;      // Music that is about to be added to a playlist: add, name

const showPath = file => 'playlists/show/' + encodeURIComponent(file);
function setOpened(file, list) {
    opened = Object.assign({file: file, all: !!opened && opened.file === file && opened.all, scroll: 0}, list);
}
function openPlaylist(file) {
    const here = sameSheet();
    return send(showPath(file)).then(list => {
        if (!here()) return;
        setOpened(file, list);
        showPlaylist();
    }).catch(quiet);
}

function showPlaylist(stay) {
    const name = playlistName(opened.file), songs = opened.songs, shown = opened.all ? songs : songs.slice(0, LISTED);
    const scroll = stay ? opened.scroll : 0;
    const change = opened.editable ? '<button id="rename-playlist">Rename</button><button id="delete-playlist">Delete</button>' : '';
    openSheet(`<h2>${esc(name)}</h2><p><small>${plural(songs.length, 'song')}${editing.on && !opened.editable ? '. Made by another program. To change it, add it to a new playlist.' : ''}</small></p>
        ${songs.length ? addButtons('playlist/' + encodeURIComponent(opened.file), name, {playlist: opened.file}, change)
            : `<div class="empty"><b>No songs yet</b>Open a song or an album and choose \u201cAdd to playlist\u201d.</div><div class="actions">${change}<button class="full" data-close>Close</button></div>`}
        ${shown.map((song, i) => listedRow(song, i)).join('')}
        ${shown.length < songs.length ? `<button class="chip wide" id="all-listed">Show all ${songs.length} songs</button>` : ''}`);
    $('sheet-body').scrollTop = scroll;
}

const listedName = song => song.title || fileName(song.path);
const listedRow = (song, i) => {
    const row = text(listedName(song), [song.artist, songLength(song)].filter(Boolean).join(' \u00b7 '));
    return `<div class="row">${opened.editable || song.known ? `<button class="open" data-listed="${i}">${row}</button>` : row}</div>`;
};

// What to do with a song that is in a playlist
function openListed(index) {
    const song = opened.songs[index], last = opened.songs.length - 1;
    if (!$('back-to-playlist')) opened.scroll = $('sheet-body').scrollTop;
    const button = (action, label, off) => `<button data-arrange="${action}" data-index="${index}"${off ? ' disabled' : ''}>${label}</button>`;
    const path = 'addsong/' + encodeURIComponent(song.skey), name = listedName(song);
    openSheet(`<h2>${esc(name)}</h2><p><small>${esc([song.artist, `${index + 1} of ${last + 1} in ${playlistName(opened.file)}`].filter(Boolean).join(' \u00b7 '))}</small></p><div class="actions">
        ${song.known ? `<button class="main" data-add="${esc(path)}?when=now" data-name="${esc(name)}" data-done="Playing">Play now</button>
        <button data-add="${esc(path)}" data-name="${esc(name)}">Add to queue</button>` : ''}
        ${opened.editable ? button('up', 'Move up', !index) + button('down', 'Move down', index === last) + button('first', 'Move to the top', !index) + button('last', 'Move to the end', index === last) + button('remove', 'Remove') : ''}
        <button${opened.editable ? '' : ' class="full"'} id="back-to-playlist">Back to playlist</button></div>`);
}

function arrange(action, index) {
    const file = opened.file, name = listedName(opened.songs[index]), last = opened.songs.length - 1;
    const data = {file: file, rev: opened.rev, index: index};
    const to = {up: index - 1, down: index + 1, first: 0, last: last}[action];
    const scroll = opened.scroll, here = sameSheet();
    const reload = () => api(showPath(file)).then(list => {
        if (list.Error) throw new Error(list.Error);
        if (!here()) return false;
        setOpened(file, list);
        opened.scroll = scroll;
        return true;
    });
    busy((action === 'remove' ? change('remove', data) : change('move', Object.assign({to: to}, data))).then(answer => {
        if (action === 'remove') toast(`Removed ${name}`, () => undoPlaylist(answer.undo));
        return reload().then(open => {
            if (!open) return;
            if (action === 'remove') showPlaylist(true); else openListed(to);
        });
    }).catch(error => {
        if (error.message === 'cancelled') return;
        // Another screen can have changed or deleted it: show what is there now
        reload().then(open => { if (open) showPlaylist(true); }).catch(() => { if (here()) closeSheet(); });
    }));
}

const undoPlaylist = id => change('undo', {id: id}).then(answer => {
    toast(`${playlistName(answer.file)} is as before`);
    if (!$('sheet').hidden && opened && opened.file === answer.file) openPlaylist(answer.file);
}).catch(quiet);

// The sheet takes no taps until the change is done
function busy(work) {
    const here = sameSheet();
    $('sheet-body').classList.add('busy');
    return work.catch(quiet).then(() => { if (here()) $('sheet-body').classList.remove('busy'); });
}

// Choose the playlist that gets this music
function collect(add, name) {
    collecting = {add: add, name: name};
    const own = playlists.filter(list => list.editable && list.file !== add.playlist);
    openSheet(`<h2>Add to playlist</h2><p><small>${esc(name)}</small></p><div class="menu">
        <button id="collect-new">New playlist\u2026</button>
        ${own.map(list => `<button data-into="${esc(list.file)}">${esc(playlistName(list.file))}</button>`).join('')}
        </div><div class="actions"><button class="full" data-close>Close</button></div>`);
}

function askName(title, name, done, detail) {
    openSheet(`<form id="name-form"><h2>${esc(title)}</h2>${detail ? `<p><small>${esc(detail)}</small></p>` : ''}
        <input class="name" id="name" aria-label="Name of the playlist" placeholder="Name" maxlength="80" autocomplete="off" enterkeyhint="done" value="${esc(name)}">
        <div class="actions"><button type="button" data-close>Cancel</button><button type="submit" class="main">Save</button></div></form>`);
    $('name-form').addEventListener('submit', event => {
        event.preventDefault();
        const typed = $('name').value.trim();
        if (!typed) return $('name').focus();
        $('name').blur();       // Hide the keyboard
        busy(done(typed, sameSheet()));
    });
    $('name').focus();
}

function openMore() {
    openSheet(`<h2>TinySonos</h2><p><small>${version ? 'Version ' + esc(version) : ''}</small></p><div class="menu">
        <button data-send="stop" data-say="Stopped">Stop<small>End playback and keep the queue</small></button>
        <button data-send="disconnect" data-say="Other app stopped">Stop another app<small>End what Apple Music, Spotify or Alexa plays here</small></button>
        <button data-send="rescan" data-say="Speakers checked">Look for speakers</button>
        <button data-send="loaddb" data-say="Looking for new music">Look for new music<small>${library.songs ? library.songs.toLocaleString() + ' songs in ' + library.albums.toLocaleString() + ' albums' : ''}</small></button>
        <a href="classic.html">Classic page</a>
        </div>${editing.problem ? `<p><small>Playlists can not be changed here. ${esc(editing.problem)}</small></p>` : ''}${music.uploads_problem ? `<p><small>Music can not be added here. ${esc(music.uploads_problem)}</small></p>` : ''}${music.editing_problem && music.editing_problem !== editing.problem ? `<p><small>Names and covers can not be corrected here. ${esc(music.editing_problem)}</small></p>` : ''}<div class="actions"><button data-close>Close</button></div>`);
}

// ---------------------------------------------------------------------------
// Queue
// ---------------------------------------------------------------------------

let queue = [], queueKey = null;
let queueMoved = 0;     // Time when the list changed by itself
function loadQueue() {
    if (tab !== 'queue') {
        return api('queuedepth').then(data => { $('queue-count').textContent = data.queuedepth || ''; }).catch(quiet);
    }
    return api('queue').then(songs => showQueue(songs)).catch(quiet);
}

function showQueue(songs, own) {
    const key = songs.map(song => song.qid).join();
    if (key === queueKey) return;       // Nothing new, so do not disturb the list
    queueKey = key;
    queue = songs;
    if (!own) queueMoved = Date.now();
    $('queue-count').textContent = songs.length || '';
    const minutes = Math.round(songs.reduce((sum, song) => sum + toSeconds(song.length), 0) / 60);
    const time = minutes > 90 ? `${Math.round(minutes / 60)} hours` : plural(minutes, 'minute');
    const scroll = $('queue').scrollTop, drawn = $('queue-list') ? $('queue-list').children.length : 0;
    $('queue').innerHTML = songs.length
        ? `<div class="bar"><h2>${plural(songs.length, 'song')}${minutes ? ', ' + time : ''}</h2>${editing.on ? '<button class="chip" id="save-queue">Save as playlist</button>' : ''}<button class="chip" id="clear">Clear</button></div><div id="queue-list"></div>`
        : '<div class="empty"><b>Nothing queued</b>Add an album or a playlist and it plays right away.</div><button class="chip" data-tab="music">Find music</button>';
    do drawSongs(); while ($('queue-list') && $('queue-list').children.length < Math.min(drawn, songs.length));
    $('queue').scrollTop = scroll;
}

const songRows = songs => songs.map(song => {
    const name = esc(song.title || fileName(song.path));
    return `<div class="row"><button class="open" data-queued="${song.qid}"><span class="thumb square">${cover(song.album_art)}</span>${text(song.title || fileName(song.path), [song.artist, songLength(song)].filter(Boolean).join(' \u00b7 '))}</button>` +
        `<button class="round" data-edit="next" data-qid="${song.qid}" aria-label="Play ${name} next">${icon('up')}</button>` +
        `<button class="round" data-edit="remove" data-qid="${song.qid}" aria-label="Remove ${name}">${icon('close')}</button></div>`;
}).join('');

// Change one song of the queue: show it at once, and let the server confirm
function editQueue(action, qid) {
    const song = queue.filter(entry => entry.qid === qid)[0];
    if (!song) return toast('This song is no longer in the queue.');
    const name = song.title || fileName(song.path), others = queue.filter(entry => entry !== song);
    const path = {play: `play/${qid}`, remove: `remove/${qid}`, next: `move/${qid}/0`, last: `move/${qid}/${others.length}`}[action];
    showQueue(action === 'next' ? [song].concat(others) : action === 'last' ? others.concat([song]) : others, true);
    send('queue/' + path).then(() => {
        if (action === 'remove') toast(`Removed ${name}`, () => undoQueue(qid));
        else toast(action === 'play' ? `Playing ${name}` : action === 'next' ? `Up next: ${name}` : `${name} is last now`);
    }).catch(() => { queueKey = null; loadQueue(); });
}
// Names a song that was removed, because another screen can have removed something since
const undoQueue = qid => send('queue/undo/' + qid).catch(quiet);

// ---------------------------------------------------------------------------
// Rooms
// ---------------------------------------------------------------------------

function loadRooms() {
    return api('speakers').then(data => {
        rooms = Object.keys(data).sort((a, b) => a.localeCompare(b)).map(name => Object.assign({name: name}, data[name]));
        showRooms();
    }).catch(quiet);
}

function showRooms() {
    const on = rooms.filter(room => room.state), lead = on.filter(room => room.ip === state.zone)[0] || on[0];
    $('where').innerHTML = `${icon('speaker')}<span>${esc(lead ? lead.name : 'Rooms')}</span>${on.length > 1 ? `<i>+ ${on.length - 1}</i>` : ''}`;
    $('rooms-count').textContent = on.length || '';
    // Do not redraw under a finger
    if (tab !== 'rooms' || settling(roomTouched)) return;
    $('rooms').innerHTML = `<div class="bar"><h2>Where it plays</h2>${on.length < rooms.length ? '<button class="chip" id="everywhere">Everywhere</button>' : ''}</div>` +
        (rooms.length ? '' : '<div class="empty"><b>No speakers found</b>Check that they have power and WiFi.</div>') +
        rooms.map((room, i) => `<div class="room${room.state ? ' on' : ''}"><div class="room-head">${text(room.name, room.state ? 'On' : 'Off')}${room.state ? '' : `<button class="chip" data-move="${i}">${icon('here')}Move here</button>`}<button class="switch" role="switch" aria-checked="${!!room.state}" data-room="${i}" aria-label="Play in ${esc(room.name)}"></button></div>${room.state ? `<div class="volume"><input type="range" min="0" data-volume="${i}" aria-label="Volume in ${esc(room.name)}"><output></output></div>` : ''}</div>`).join('');
    $('rooms').querySelectorAll('[data-volume]').forEach(slider => drawVolume(slider, slider.nextElementSibling, rooms[slider.dataset.volume].volume));
}

// Sonos needs a moment to regroup; keep the list from being tapped meanwhile
function regroup(work, message) {
    $('rooms').classList.add('busy');
    return work.then(() => { toast(message); return new Promise(done => setTimeout(done, 700)); })
        .catch(quiet)
        .then(() => Promise.all([loadState(), loadRooms()]))
        .then(() => $('rooms').classList.remove('busy'));
}

function switchRoom(room) {
    const others = rooms.filter(other => other.state && other !== room);
    if (room.state && !others.length) return toast('One room has to stay on.');
    let work = send((room.state ? 'speaker_unjoin/' : 'speaker_join/') + room.ip);
    if (room.state && room.coordinator && state.state !== 'PLAYING') {
        // The server follows the others by itself only during playback
        work = work.then(() => new Promise(done => setTimeout(done, 700))).then(() => send('setzone/' + others[0].ip));
    }
    regroup(work, room.state ? `${room.name} is off` : `${room.name} is on`);
}

// ---------------------------------------------------------------------------
// Taps
// ---------------------------------------------------------------------------

function showTab(name) {
    tab = name;
    ['music', 'queue', 'rooms'].forEach(id => {
        $(id).hidden = id !== name;
        $('tab-' + id).setAttribute('aria-selected', String(id === name));
    });
    if (name === 'queue') loadQueue();
    if (name === 'rooms') { showRooms(); loadRooms(); }
}

const buttons = {
    play: () => {
        const command = external || state.state === 'PLAYING' ? 'pause' : 'play';
        state.state = command === 'play' ? 'PLAYING' : 'PAUSED';    // Answer the finger at once
        external = false;
        showNow();
        send(command).catch(quiet).then(() => setTimeout(() => { loadState(); loadNow(); }, 800));
    },
    next: () => send('next').catch(quiet),
    prev: () => send('prev').then(() => { now.position = 0; showPosition(); }).catch(quiet),
    shuffle: () => { state.shuffle = !state.shuffle; showNow(); send('toggle/shuffle').catch(loadState); },
    repeat: () => { state.repeat = !state.repeat; showNow(); send('toggle/repeat').catch(loadState); },
    quieter: () => stepVolume(-VOLUME_STEP),
    louder: () => stepVolume(VOLUME_STEP),
    where: () => { showTab('rooms'); $('rooms').scrollIntoView({block: 'nearest'}); },
    'open-more': openMore,
    'open-wall': () => { $('wall').hidden = false; showWall(); },
    wall: () => { $('wall').hidden = true; },
    everywhere: () => regroup(rooms.filter(room => !room.state)
        .reduce((before, room) => before.then(() => send('speaker_join/' + room.ip)), Promise.resolve()), 'Playing everywhere'),
    'find-clear': () => { $('find').value = ''; find(); $('find').focus(); },
    'new-playlist': () => askName('New playlist', '', (name, here) => change('new', {name: name}).then(answer => here() && openPlaylist(answer.file))),
    'save-queue': () => askName('Save as playlist', '', (name, here) => change('new', {name: name, add: {queue: true}}).then(answer => { if (here()) closeSheet(); toast(`Saved ${plural(answer.added, 'song')} as ${playlistName(answer.file)}`); }), 'The current song and everything that is up next'),
    'collect-new': () => {
        const what = collecting;
        askName('New playlist', '', (name, here) => change('new', {name: name, add: what.add}).then(answer => { if (here()) closeSheet(); toast(`Added ${what.name} to ${playlistName(answer.file)}`); }), what.name);
    },
    'rename-playlist': () => {
        const file = opened.file;
        askName('Rename playlist', playlistName(file), (name, here) => change('rename', {file: file, name: name}).then(answer => here() && openPlaylist(answer.file)));
    },
    'delete-playlist': () => {
        const name = playlistName(opened.file), here = sameSheet();
        busy(change('delete', {file: opened.file}).then(answer => { if (here()) closeSheet(); toast(`Deleted ${name}`, () => undoPlaylist(answer.undo)); }));
    },
    'add-music': () => showUpload(),
    'upload-status': () => showUpload(),
    'choose-songs': () => $('pick-songs').click(),
    'choose-folder': () => $('pick-folder').click(),
    'choose-cover': () => $('pick-cover').click(),
    'original-cover': () => correct('nocover', {}, `Original cover for ${correcting.name}`),
    'delete-music': () => correct('delete', {}, `Deleted ${correcting.name}`),
    'stop-upload': () => { uploading.stop = true; if (uploading.request) uploading.request.abort(); if (uploading.wake) uploading.wake(); },
    'add-similar': () => addMusic(uploading.similar.map(item => Object.assign({}, item, {again: true})), {failed: uploading.failed}),
    'retry-upload': () => addMusic(uploading.failed, {similar: uploading.similar}),
    'all-listed': () => { opened.all = true; showPlaylist(true); },
    'back-to-playlist': () => showPlaylist(true),
    'pin-ok': () => closePin(true),
    'pin-cancel': () => closePin(false),
    'all-songs': () => { songs.all = true; showLibrary(); },
    clear: () => {
        const qid = queue[0].qid;
        showQueue([], true);
        send('queue/clear').then(() => toast('Queue cleared', () => undoQueue(qid))).catch(() => { queueKey = null; loadQueue(); });
    }
};

document.addEventListener('click', event => {
    if (event.target === $('sheet')) return closeSheet();
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    // The list moved just before the finger came down, so this may not be the song that was meant
    if ($('queue').contains(button) && Date.now() - queueMoved < 400) return;
    if ($('library').contains(button) && Date.now() - libraryMoved < 400) return;
    if (data.digit) typeDigit(data.digit);
    else if (buttons[button.id]) buttons[button.id]();
    else if (data.song) openSong(data);
    else if (data.queued) openQueued(Number(data.queued));
    else if (data.edit) { closeSheet(); editQueue(data.edit, Number(data.qid)); }
    else if (data.tab) showTab(data.tab);
    else if (data.album) openAlbum(data.album);
    else if (data.playlist) openPlaylist(data.playlist);
    else if (data.collect) collect(JSON.parse(data.collect), data.name);
    else if (data.into) {
        const what = collecting, here = sameSheet();
        busy(change('add', {file: data.into, add: what.add}).then(() => { if (here()) closeSheet(); toast(`Added ${what.name} to ${playlistName(data.into)}`); }));
    } else if (data.listed) openListed(Number(data.listed));
    else if (data.arrange) arrange(data.arrange, Number(data.index));
    else if (data.correct) openEdit(data.correct, data.key, data.from);
    else if (data.room) switchRoom(rooms[data.room]);
    else if (data.move) regroup(send('setzone/' + rooms[data.move].ip), `Music moved to ${rooms[data.move].name}`);
    else if ('close' in data) closeSheet();
    else if (data.add) {
        send(data.add).then(() => toast(`${data.done || 'Added'} ${data.name}`)).catch(quiet);
        if (!('stay' in data)) closeSheet();
    } else if (data.send) {
        closeSheet();
        send(data.send).then(() => { toast(data.say); if (data.send === 'loaddb') { libraryKey = ''; loadLibrary(); } refresh(); }).catch(quiet);
    }
});
document.addEventListener('keydown', event => {
    if (!$('pin').hidden) {     // A keyboard works as well
        if (/^[0-9]$/.test(event.key)) typeDigit(event.key);
        else if (event.key === 'Backspace') typeDigit('delete');
        else if (event.key === 'Enter' && event.target.tagName !== 'BUTTON') closePin(true);
        else if (event.key === 'Escape') closePin(false);
        return;
    }
    if (event.key === 'Escape') { closeSheet(); $('wall').hidden = true; }
});
['pick-songs', 'pick-folder'].forEach(id => $(id).addEventListener('change', picked));
$('pick-cover').addEventListener('change', event => {
    const file = event.target.files[0];
    event.target.value = '';
    if (file) chooseCover(file);
});
document.addEventListener('dragover', event => { if (music.uploads) event.preventDefault(); });
document.addEventListener('drop', event => {
    if (!music.uploads) return;
    event.preventDefault();
    const items = Array.from(event.dataTransfer.items || []).map(item => item.webkitGetAsEntry && item.webkitGetAsEntry()).filter(Boolean);
    const files = Array.from(event.dataTransfer.files).map(file => ({file: file, folder: ''}));
    if (!items.length && !files.length) return;
    (items.length ? Promise.all(items.map(entry => readEntry(entry, ''))).then(joined) : Promise.resolve(files))
        .then(addMusic).catch(() => toast('Could not read these files.'));
});
window.addEventListener('beforeunload', event => {
    if (uploading && uploading.running) { event.preventDefault(); event.returnValue = ''; }
});
$('volume').addEventListener('input', event => setVolume(Number(event.target.value)));
$('rooms').addEventListener('input', event => {
    const room = rooms[event.target.dataset.volume];
    if (!room) return;
    roomTouched = Date.now();
    volumeTouched = 0;      // The main volume follows, so the known one is old
    room.volume = Number(event.target.value);
    drawVolume(event.target, event.target.nextElementSibling, room.volume, true);
    sendVolume(`speaker_vol/${room.ip}/`, room.volume);
    updateLater();
});
$('seek').addEventListener('input', event => {
    if (dragOver) return showPosition();
    if (!dragging) dragged = now.qid;
    dragging = true;
    now.position = Number(event.target.value);
    $('elapsed').textContent = clockTime(now.position);
    $('remaining').textContent = '-' + clockTime(now.duration - now.position);
    fillSlider(event.target);
});
// The end of the touch, also if there is no change event
['pointerup', 'pointercancel', 'touchend', 'touchcancel', 'mouseup'].forEach(name =>
    document.addEventListener(name, () => setTimeout(() => { dragging = dragOver = false; }, 100)));
$('seek').addEventListener('change', event => {
    dragging = false;
    if (dragOver) { dragOver = false; return showPosition(); }
    // The last second would end the song before the finger is gone
    now.position = Math.min(Number(event.target.value), Math.max(0, now.duration - 2));
    seekTime = Date.now();
    showPosition();
    send('seek/' + Math.round(now.position) + (now.qid ? '/' + now.qid : '')).catch(loadNow);
});
$('find').addEventListener('input', () => { $('music').scrollTop = 0; find(); });
$('find').addEventListener('keydown', event => { if (event.key === 'Enter') $('find').blur(); });   // Hide the keyboard
document.addEventListener('scroll', event => {
    // The panes scroll on tablets, the page itself on phones
    const box = event.target === document ? document.documentElement : event.target;
    if (box.scrollHeight - box.scrollTop - box.clientHeight < 800) (tab === 'queue' ? drawSongs : drawAlbums)();
}, true);

// ---------------------------------------------------------------------------
// Updates
// ---------------------------------------------------------------------------

function connect() {
    const events = new EventSource('/events');
    const on = (name, action) => events.addEventListener(name, event => action(JSON.parse(event.data)));
    on('connected', () => { live = true; refresh(); });
    on('playback_state', data => { Object.assign(state, data); showNow(); });
    on('track_changed', data => {
        if (!data.title) return loadNow();      // Only the file name is known, or nothing is left
        now = {title: data.title, artist: data.artist || '', album: data.album || '', art: data.album_art || '',
               qid: data.qid, position: 0, duration: toSeconds(data.duration)};
        external = false;
        mismatches = 0;
        showNow();
        setTimeout(loadNow, 1500);      // Sonos knows the exact position by then
    });
    on('position_changed', data => { now.position = data.position; seekTime = Date.now(); showPosition(); });
    on('library_changed', loadLibrary);
    on('library_status', showLibraryStatus);
    on('playlists_changed', loadPlaylists);
    on('queue_changed', loadQueue);
    on('volume_changed', data => {
        if (settling(volumeTouched)) return updateLater();     // Echo of our own change
        state.volume = data.volume;
        showVolume();
    });
    events.onerror = () => {
        live = false;
        if (events.readyState === 2) setTimeout(connect, 5000);     // Closed for good; otherwise it reconnects itself
    };
}

function refresh() {
    return Promise.all([loadState(), loadNow(), loadQueue(), loadRooms(), loadLibraryStatus()]);
}

let version = '';
function checkVersion() {
    api('stats').then(data => {
        if (version && version !== data.tinysonos) {        // The server was updated
            if (!uploading || !uploading.running) location.reload();
            return;
        }
        version = data.tinysonos;
    }).catch(quiet);
}

let ticks = 0;
setInterval(() => {
    if (document.hidden) return;
    ticks++;
    if ((external || state.state === 'PLAYING') && !dragging) {
        now.position = now.duration ? Math.min(now.duration, now.position + 1) : now.position + 1;
        showPosition();
    }
    showWall();
    if (ticks % (live && !failures ? 10 : 3) === 0) loadNow();
    if (ticks % (live ? 30 : 6) === 0) { loadState(); loadQueue(); }
    if (ticks % (tab === 'rooms' ? 10 : 60) === 0) loadRooms();
    if (ticks % 60 === 0) checkVersion();
    if (ticks % (albums ? LIBRARY_AGE : 5) === 0) loadLibrary();
}, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });

[['open-wall', 'wall'], ['open-more', 'more'], ['quieter', 'minus'], ['louder', 'plus'], ['prev', 'prev'], ['next', 'next'],
 ['shuffle', 'shuffle'], ['repeat', 'repeat'], ['find-icon', 'find'], ['find-clear', 'close']].forEach(([id, name]) => { $(id).innerHTML = icon(name); });
$('pin-pad').innerHTML = [1, 2, 3, 4, 5, 6, 7, 8, 9].map(digit => `<button data-digit="${digit}">${digit}</button>`).join('') +
    `<span></span><button data-digit="0">0</button><button data-digit="delete" aria-label="Delete digit">${icon('close')}</button>`;
showTab('music');
showNow();
showRooms();
showLibrary();
loadLibrary();
checkVersion();
connect();
if (!window.EventSource) refresh();
}());
