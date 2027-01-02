import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Subject } from 'rxjs';
import { DownloadsService } from '../services/downloads.service';
import { ImportTurnService } from '../services/import-turn.service';
import { ImportTabComponent } from './import-tab.component';

const candidate = (id: string, score: number, title = `Song ${id}`) => ({
  id,
  title,
  artist: 'Band',
  album: 'Album',
  duration_s: 185,
  score,
});
const source = (title: string, album = '') => ({
  source_id: `id-${title}`,
  title,
  artists: ['Band', 'Guest'],
  album,
  duration_ms: 185000,
});
const JOB = {
  id: 'job1',
  state: 'done',
  playlist_name: 'Road trip',
  source: 'spotify',
  total: 3,
  done: 3,
  error: null,
  warnings: ['Only the first songs were read.'],
  rows: [
    { index: 0, source: source('One'), status: 'matched', candidates: [candidate('a', 0.97)] },
    {
      index: 1,
      source: source('Two'),
      status: 'uncertain',
      candidates: [candidate('b', 0.72), candidate('c', 0.65)],
    },
    { index: 2, source: source('=Three', 'LP'), status: 'missing', candidates: [] },
  ],
};

describe('ImportTabComponent', () => {
  let http: HttpTestingController;
  let fixture: ComponentFixture<ImportTabComponent>;
  let root: HTMLElement;

  const downloads = {
    queue: new Map<string, object>(),
    done: new Map<string, object>(),
    queueChanged: new Subject<void>(),
    doneChanged: new Subject<void>(),
    updated: new Subject<void>(),
  };

  beforeEach(async () => {
    sessionStorage.clear();
    downloads.queue.clear();
    downloads.done.clear();
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', undefined); // follow the job by asking
    TestBed.configureTestingModule({
      imports: [ImportTabComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: DownloadsService, useValue: downloads },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    open(null);
  });

  /** Open the page; *current* is the review that the server still has. */
  const open = (current: { id: string } | null, page = 'import') => {
    fixture = TestBed.createComponent(ImportTabComponent);
    fixture.componentRef.setInput('page', page);
    root = fixture.nativeElement;
    http.expectOne('api/import').flush({ id: current?.id ?? null });
    if (current) {
      http.expectOne('api/import/job1').flush(current);
    }
    fixture.detectChanges();
  };

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const button = (text: string) =>
    Array.from(root.querySelectorAll('button')).find((b) => b.textContent?.trim() === text)!;
  const press = (text: string) => {
    button(text).click();
    fixture.detectChanges();
  };
  const rows = () => Array.from(root.querySelectorAll<HTMLElement>('.track'));
  const ticks = () => rows().map((row) => row.querySelector('input')!.checked);
  const filters = () =>
    Array.from(root.querySelectorAll('.filters button')).map((b) => b.textContent!.trim());
  const text = () => root.textContent!.replace(/\s+/g, ' ');

  const match = () => {
    fixture.componentInstance.url = ' https://open.spotify.com/playlist/x ';
    fixture.componentInstance.startImport();
    const request = http.expectOne('api/import');
    expect(request.request.body).toEqual({ url: 'https://open.spotify.com/playlist/x' });
    request.flush({ ...JOB, rows: undefined, state: 'fetching', total: 0, done: 0 });
    turnIs('me', true);
  };
  const turnIs = (holder: string | null, mine = false) => {
    if (!http.match('api/importer').map((request) => request.flush({ holder, mine })).length) {
      TestBed.inject(ImportTurnService).refresh();
      http.expectOne('api/importer').flush({ holder, mine });
    }
    fixture.detectChanges();
  };
  const review = (playlists: object[] = [], job: object = JOB) => {
    match();
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...job, rows: undefined });
    http.expectOne('api/import/job1').flush(job);
    http.expectOne('api/playlists').flush({ playlists });
    expect(location.hash).toBe('#/review');
    fixture.componentRef.setInput('page', 'review');
    fixture.detectChanges();
  };

  it('no longer claims that nothing is ever downloaded', () => {
    expect(text()).toContain('Import a playlist');
    review();
    expect(text()).not.toMatch(/nothing is/i);
  });

  it('shows the progress, then the error when the import fails', () => {
    match();
    expect(text()).toContain('Reading playlist…');
    expect(button('Match').disabled).toBe(true);
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined, state: 'matching', done: 1 });
    fixture.detectChanges();
    expect(text()).toContain('Matching 1 / 3 tracks…');

    vi.advanceTimersByTime(1000);
    http
      .expectOne('api/import/job1')
      .flush({ ...JOB, rows: undefined, state: 'error', error: 'That playlist is private.' });
    fixture.detectChanges();
    expect(text()).toContain('That playlist is private.');
    expect(button('Match').disabled).toBe(false);
  });

  it('asks for the progress when the live updates fail', () => {
    let live!: { onmessage: (m: unknown) => void; onerror: () => void; close: () => void };
    vi.stubGlobal(
      'EventSource',
      class {
        constructor(url: string) {
          expect(url).toBe('api/import/job1/events');
          live = { onmessage: vi.fn(), onerror: vi.fn(), close: vi.fn() };
          return live;
        }
      },
    );
    match();
    live.onmessage({ data: JSON.stringify({ ...JOB, rows: undefined, state: 'matching', done: 2 }) });
    fixture.detectChanges();
    expect(text()).toContain('Matching 2 / 3 tracks…');

    live.onerror();
    expect(live.close).toHaveBeenCalled();
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').flush(JOB);
  });

  const offline = () => new ProgressEvent('error');

  it('goes on with an import when the server was out of reach for a moment', () => {
    match();
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').error(offline());
    fixture.detectChanges();
    expect(button('Match').disabled).toBe(true);
    vi.advanceTimersByTime(1000);
    http.expectOne('api/import/job1').flush('', { status: 502, statusText: 'Bad Gateway' });
    vi.advanceTimersByTime(1000);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').error(offline());
    vi.advanceTimersByTime(1000);
    http.expectOne('api/import/job1').flush(JOB);
    http.expectOne('api/playlists').flush({ playlists: [] });
    fixture.componentRef.setInput('page', 'review');
    fixture.detectChanges();
    expect(rows().length).toBe(3);
    expect(text()).not.toContain("Can't reach the server");
  });

  it('gives up on a server that stays away', () => {
    match();
    vi.advanceTimersByTime(0);
    for (let i = 0; i <= 120; i++) {
      http.match('api/import/job1').forEach((request) => request.error(offline()));
      vi.advanceTimersByTime(1000);
    }
    fixture.detectChanges();
    expect(text()).toContain("Can't reach the server.");
    expect(button('Match').disabled).toBe(false);
  });

  it('waits for an answer that takes longer than a second', () => {
    match();
    vi.advanceTimersByTime(0);
    const slow = http.expectOne('api/import/job1');
    vi.advanceTimersByTime(5000);
    expect(slow.cancelled).toBe(false);
    http.expectNone('api/import/job1');
  });

  it('ticks only certain matches, counts, filters and ticks in bulk', () => {
    review();
    expect(text()).toContain('Only the first songs were read.');
    expect(ticks()).toEqual([true, false, false]);
    expect(rows()[2].querySelector('input')!.disabled).toBe(true);
    expect(filters()).toEqual([
      'All (3)', 'Matched (1)', 'Uncertain (1)', 'Missing (1)', 'Not downloaded (2)',
    ]);
    expect(text()).toContain('1 of 3 songs selected');

    rows()[1].querySelector('input')!.click();
    fixture.detectChanges();
    expect(text()).toContain('2 of 3 songs selected');
    press('Untick all uncertain');
    expect(ticks()).toEqual([true, false, false]);
    rows()[0].querySelector('input')!.click();
    fixture.detectChanges();
    expect(button('Create playlist').disabled).toBe(true);
    press('Tick all matched');
    expect(ticks()).toEqual([true, false, false]);

    press('Uncertain (1)');
    expect(rows().length).toBe(1);
    press('All (3)');
    expect(rows().length).toBe(3);
  });

  it('lists what is not downloaded yet: uncertain, missing and unsure on YouTube', () => {
    search();
    finishSearch();
    press('Not downloaded (4)');
    const titles = () => rows().map((row) => row.querySelector('.song div')!.textContent);
    expect(titles()).toEqual(['Two', '=Three', 'Four', 'Five']);
    expect(rows()[2].textContent).toContain('unsure');

    starting('Download selected (1)').click();
    http.expectOne('api/import/job1/download').flush({ queued: 1 });
    fixture.detectChanges();
    expect(titles()).toEqual(['Two', 'Four', 'Five']);
    expect(filters()).toContain('Not downloaded (3)');
  });

  it('filters the songs YouTube was unsure about, until they are sent to the queue', () => {
    search();
    expect(filters().some((name) => name.startsWith('Unsure'))).toBe(false);
    finishSearch();
    press('Unsure on YouTube (1)');
    expect(rows().map((row) => row.querySelector('.song div')!.textContent)).toEqual(['Four']);

    rows()[0].querySelector<HTMLButtonElement>('[aria-label="Download Four now"]')!.click();
    http.expectOne('api/import/job1/download').flush({ queued: 1 });
    fixture.detectChanges();
    expect(filters()).toContain('Unsure on YouTube (0)');
    expect(rows()).toEqual([]);
  });

  // --- one person at a time ---

  it('says who is using the importer, and lets nobody else start', () => {
    turnIs('bob');
    expect(text()).toContain('bob is using the importer.');
    expect(button('Match').disabled).toBe(true);
    fixture.componentInstance.url = 'https://open.spotify.com/playlist/x';
    fixture.componentInstance.startImport();
    http.expectNone('api/import');

    turnIs(null);
    expect(text()).not.toContain('is using the importer');
    expect(button('Match').disabled).toBe(false);
  });

  it('keeps a review for later while somebody else has the importer', () => {
    review();
    turnIs('bob');
    expect(text()).toContain('Your review is kept until then.');
    for (const name of ['Create playlist', 'Check again', 'Find missing (1)']) {
      expect(button(name).disabled).toBe(true);
    }
    expect(rows().length).toBe(3);
    turnIs(null);
    expect(button('Create playlist').disabled).toBe(false);
  });

  it('finishes, and leads back to the review', () => {
    review();
    press('Finish');
    const request = http.expectOne('api/importer');
    expect(request.request.method).toBe('DELETE');
    request.flush({ holder: null, mine: false });
    expect(location.hash).toBe('#/import');
    fixture.componentRef.setInput('page', 'import');
    fixture.detectChanges();
    expect(button('Finish')).toBeUndefined();
    expect(root.querySelector('a')!.getAttribute('href')).toBe('#/review');
    expect(text()).toContain('Back to your review of “Road trip”');
  });

  it('finishing while songs are matched stops following them', () => {
    match();
    press('Finish');
    http.expectOne({ method: 'DELETE', url: 'api/importer' }).flush({ holder: null, mine: false });
    fixture.detectChanges();
    vi.advanceTimersByTime(5000);
    http.expectNone('api/import/job1');
    expect(button('Match').disabled).toBe(false);
  });

  it('tells the server about a busy user once a minute, and only in their own turn', () => {
    const act = () => root.dispatchEvent(new Event('pointerdown'));
    act();
    http.expectNone('api/importer');
    review();
    act();
    act();
    const kept = http.expectOne({ method: 'POST', url: 'api/importer' });
    kept.flush({ holder: 'me', mine: true });
    vi.advanceTimersByTime(60_000);
    act();
    http.expectOne({ method: 'POST', url: 'api/importer' });
  });

  it('creates the playlist from the ticked rows and the chosen matches', () => {
    review();
    const select = rows()[1].querySelector('select')!;
    expect(select.options[1].textContent).toBe('Song c · Band · Album · 3:05 (65%)');
    select.value = '1';
    select.dispatchEvent(new Event('change'));
    rows()[1].querySelector('input')!.click();
    fixture.componentInstance.isPublic.set(true);
    fixture.detectChanges();
    press('Create playlist');

    const request = http.expectOne('api/import/job1/create');
    expect(request.request.body).toEqual({
      name: 'Road trip',
      song_ids: ['a', 'c'],
      public: true,
      append_to: null,
    });
    request.flush({ id: 'p1', name: 'Road trip', added: 2, url: 'https://music.example/p1' });
    expect(location.hash).toBe('#/done');
    fixture.componentRef.setInput('page', 'done');
    fixture.detectChanges();
    expect(text()).toContain('Created "Road trip" with 2 tracks.');
    expect(root.querySelector('a')!.href).toBe('https://music.example/p1');
  });

  it('offers to append to a playlist of the same name', () => {
    review([{ id: 'p9', name: ' road TRIP ', song_count: 1, duration_s: 1, public: false }]);
    expect(text()).toContain('You already have a playlist with this name.');
    root.querySelectorAll<HTMLInputElement>('input[name=conflict]')[1].click();
    fixture.detectChanges();
    press('Create playlist');
    expect(http.expectOne('api/import/job1/create').request.body.append_to).toBe('p9');
  });

  it('copies the missing songs and saves them as a safe CSV', () => {
    const save = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:x');
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const write = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: write } });
    review();

    press('Copy list');
    expect(write).toHaveBeenCalledWith('Band, Guest - =Three (LP)');
    const blobs: BlobPart[][] = [];
    vi.stubGlobal(
      'Blob',
      class {
        constructor(parts: BlobPart[]) {
          blobs.push(parts);
        }
      },
    );
    press('Download CSV');
    expect(save).toHaveBeenCalled();
    expect(blobs[0][0]).toBe('"title","artists","album","note"\r\n"\'=Three","Band, Guest","LP",""\r\n');
  });

  // --- downloading what is missing ---

  const starting = (name: string) =>
    Array.from(root.querySelectorAll('button')).find((b) => b.textContent?.trim().startsWith(name))!;
  const video = (id: string, score: number, problem = '') => ({
    id,
    title: `Video ${id}`,
    channel: 'Channel',
    duration_s: 190,
    score,
    problem,
    url: `https://www.youtube.com/watch?v=${id}`,
  });
  const RUNNING = { id: 's', state: 'searching', total: 3, done: 1, error: null };
  const MANY = {
    ...JOB,
    rows: [
      ...JOB.rows,
      { index: 3, source: source('Four'), status: 'missing', candidates: [] },
      { index: 4, source: source('Five'), status: 'missing', candidates: [] },
    ],
  };
  const RESULTS = [
    { index: 2, status: 'matched', choices: [video('v2', 0.95)], reason: '' },
    {
      index: 3,
      status: 'uncertain',
      choices: [video('v3', 0.7), video('v3b', 0.66), video('v3c', 0.6, 'It has no album.')],
      reason: 'This needs a look.',
    },
    { index: 4, status: 'missing', choices: [], reason: 'YouTube only has a live recording.' },
  ];
  const finishSearch = (results: object[] = RESULTS, error: string | null = null, more = {}) => {
    vi.advanceTimersByTime(1000);
    http.expectOne('api/import/job1/search').flush({ ...RUNNING, state: 'done', error });
    http.expectOne('api/import/job1/search').flush({ ...RUNNING, state: 'done', error, results, ...more });
    fixture.detectChanges();
  };
  const search = () => {
    review([], MANY);
    starting('Find missing (3)').click();
    const request = http.expectOne('api/import/job1/search');
    expect(request.request.body).toEqual({ rows: [2, 3, 4] });
    request.flush(RUNNING);
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1/search').flush(RUNNING);
    fixture.detectChanges();
  };

  const list = (where: 'queue' | 'done', id: string, download: object) => {
    downloads.queue.clear();
    downloads.done.clear();
    downloads[where].set(`https://www.youtube.com/watch?v=${id}`, download);
    downloads[`${where}Changed`].next();
    fixture.detectChanges();
  };

  it('looks the songs of a YouTube playlist up as well', () => {
    review([], { ...JOB, source: 'youtube' });
    expect(text()).toContain('You choose what to download after that.');
    starting('Find missing (1)').click();
    expect(http.expectOne('api/import/job1/search').request.body).toEqual({ rows: [2] });
    http.expectNone('api/import/job1/download');
  });

  it('shows how far a download is, and why it failed', () => {
    search();
    finishSearch();
    starting('Download selected (1)').click();
    fixture.detectChanges();
    expect(rows()[2].textContent).toContain('Sending…');
    http.expectOne('api/import/job1/download').flush({ queued: 1 });
    fixture.detectChanges();
    expect(text()).toContain('1 song was added to the Download tab.');
    expect(text()).toContain('once they have been sorted into your library');
    expect(rows()[2].textContent).toContain('Sent to the Download tab');
    // Sent is not matched.
    expect(rows()[2].classList).toContain('missing');
    expect(rows()[2].querySelector('.video button')).toBeNull();

    list('queue', 'v2', { status: 'queued' });
    expect(rows()[2].textContent).toContain('Waiting to be downloaded');
    list('queue', 'v2', { status: 'downloading', percent: 41.6 });
    expect(rows()[2].textContent).toContain('Downloading… 42%');
    list('done', 'v2', { status: 'finished' });
    expect(rows()[2].textContent).toContain('It is being sorted into your library.');
    expect(filters().some((name) => name.startsWith('Download failed'))).toBe(false);

    list('done', 'v2', { status: 'error', msg: 'Held back: The cover is not square.' });
    press('Download failed (1)');
    expect(rows().length).toBe(1);
    expect(rows()[0].textContent).toContain('Held back: The cover is not square.');
    expect(root.querySelector('.missing-list')!.textContent).toContain('The cover is not square.');
    rows()[0].querySelector<HTMLButtonElement>('.video button')!.click();
    expect(http.expectOne('api/import/job1/download').request.body).toEqual({
      songs: [{ index: 2, video_id: 'v2' }],
    });
  });

  it('can send songs again that could not be sent', () => {
    search();
    finishSearch();
    starting('Download selected (1)').click();
    http
      .expectOne('api/import/job1/download')
      .flush({ error: 'The disk is full.' }, { status: 507, statusText: 'Full' });
    fixture.detectChanges();
    expect(text()).toContain('The disk is full.');
    expect(starting('Download selected (1)').disabled).toBe(false);
  });

  it('gives the reason for every song it did not find, and offers no bad video', () => {
    search();
    finishSearch([
      ...RESULTS.slice(1),
      {
        index: 2,
        status: 'uncertain',
        choices: [video('bad', 0.9, 'It has no album.')],
        reason: 'It has no album.',
      },
    ]);
    expect(rows()[3].textContent).toContain('This needs a look.');
    expect(rows()[4].textContent).toContain('YouTube only has a live recording.');
    expect(root.querySelector('.missing-list')!.textContent).toContain('only has a live recording');

    const radios = rows()[3].querySelectorAll<HTMLInputElement>('input[type=radio]');
    expect(Array.from(radios).map((radio) => radio.disabled)).toEqual([false, false, true]);
    expect(rows()[3].querySelectorAll('.choices > div')[2].textContent).toContain('no album');
    expect(rows()[2].textContent!.split('It has no album.').length).toBe(2);
    expect(rows()[2].querySelector('.video input[type=checkbox]')).toBeNull();
    expect(rows()[2].querySelector('[aria-label="Download =Three now"]')).toBeNull();
    expect(starting('Download selected (0)').disabled).toBe(true);
    expect(text()).toContain('0 found, 1 unsure, 2 not found.');
    expect(filters()).toContain('Unsure on YouTube (1)');
  });

  it('offers songs again that YouTube gave no answer for', () => {
    search();
    finishSearch([
      ...RESULTS.slice(0, 2),
      { index: 4, status: 'unchecked', choices: [], reason: 'YouTube could not be read.' },
    ]);
    expect(text()).toContain('1 found, 1 unsure, 0 not found, 1 not checked.');
    expect(rows()[4].textContent).toContain('YouTube could not be read.');
    starting('Find missing (1)').click();
    expect(http.expectOne('api/import/job1/search').request.body).toEqual({ rows: [4] });
  });

  // --- coming back ---

  it('brings a review back with what was found and sent', () => {
    open({
      ...MANY,
      downloads: { 2: 'v2' },
      search: { ...RUNNING, state: 'done', error: 'The app was restarted.', results: RESULTS },
    } as unknown as { id: string });
    http.expectOne('api/playlists').flush({ playlists: [] });
    expect(text()).toContain('Back to your review of “Road trip”');
    fixture.componentRef.setInput('page', 'review');
    fixture.detectChanges();
    expect(text()).toContain('The app was restarted.');
    expect(rows()[2].textContent).toContain('Sent to the Download tab');
    expect(rows()[4].textContent).toContain('YouTube only has a live recording.');
  });

  it('goes on following a search that is still running', () => {
    open(
      { ...MANY, downloads: {}, search: { ...RUNNING, results: [] } } as unknown as { id: string },
      'review',
    );
    http.expectOne('api/playlists').flush({ playlists: [] });
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1/search').flush(RUNNING);
    fixture.detectChanges();
    expect(text()).toContain('Searching YouTube… 1 / 3');
    finishSearch();
    expect(text()).toContain('1 found, 1 unsure, 1 not found.');
  });

  it('keeps what was picked while a search from before was still running', () => {
    open(
      {
        ...MANY, downloads: {}, search: { ...RUNNING, results: RESULTS.slice(0, 2) },
      } as unknown as { id: string },
      'review',
    );
    http.expectOne('api/playlists').flush({ playlists: [] });
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1/search').flush(RUNNING);
    fixture.detectChanges();
    rows()[2].querySelector<HTMLInputElement>('.video input[type=checkbox]')!.click();
    rows()[3].querySelectorAll<HTMLInputElement>('.video input[type=radio]')[1].click();
    fixture.detectChanges();
    expect(text()).toContain('Download selected (1)');
    finishSearch();
    starting('Download selected (1)').click();
    expect(http.expectOne('api/import/job1/download').request.body).toEqual({
      songs: [{ index: 3, video_id: 'v3b' }],
    });
    expect(rows()[4].textContent).toContain('YouTube only has a live recording.');
  });

  it('brings the ticks and choices back after a new login or a reload', () => {
    const job = { ...MANY, downloads: {}, search: { ...RUNNING, state: 'done', results: RESULTS } };
    const back = (now: object) => {
      fixture.destroy();
      open(now as { id: string }, 'review');
      http.expectOne('api/playlists').flush({ playlists: [] });
      fixture.detectChanges();
    };
    back(job);
    rows()[0].querySelector('input')!.click();
    const select = rows()[1].querySelector('select')!;
    select.value = '1';
    select.dispatchEvent(new Event('change'));
    rows()[1].querySelector('input')!.click();
    rows()[2].querySelector<HTMLInputElement>('.video input[type=checkbox]')!.click();
    rows()[3].querySelectorAll<HTMLInputElement>('.video input[type=radio]')[1].click();
    fixture.componentInstance.name.set('My name');
    fixture.componentInstance.isPublic.set(true);
    fixture.detectChanges();

    back(job);
    expect(ticks()).toEqual([false, true, false, false, false]);
    expect(rows()[1].querySelector('select')!.value).toBe('1');
    expect(fixture.componentInstance.picked().map((row) => row.index)).toEqual([3]);
    expect(rows()[3].querySelectorAll<HTMLInputElement>('.video input[type=radio]')[1].checked).toBe(true);
    expect(fixture.componentInstance.name()).toBe('My name');
    expect(fixture.componentInstance.isPublic()).toBe(true);

    // Found in the library since, and sent from another device.
    const found = { ...MANY.rows[2], status: 'matched', candidates: [candidate('new', 0.99)] };
    back({ ...job, rows: job.rows.map((row) => (row.index === 2 ? found : row)), downloads: { 3: 'v3b' } });
    expect(ticks()).toEqual([false, true, true, false, false]);
    expect(fixture.componentInstance.picked()).toEqual([]);

    // Another import has nothing to do with it.
    fixture.componentInstance.startOver();
    back(job);
    expect(ticks()).toEqual([true, false, false, false, false]);
  });

  it('goes on following songs that are still being matched', () => {
    open({ ...JOB, rows: undefined, state: 'matching', done: 1 } as unknown as { id: string });
    expect(text()).toContain('Matching 1 / 3 tracks…');
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').flush(JOB);
    http.expectOne('api/playlists').flush({ playlists: [] });
    expect(location.hash).toBe('#/review');
  });

  it('Spotify: searches, ticks clear matches only, and downloads what is ticked when asked', () => {
    search();
    expect(text()).toContain('Searching YouTube… 1 / 3');
    finishSearch();
    http.expectNone('api/import/job1/download');

    expect(text()).toContain('1 found, 1 unsure, 1 not found.');
    const tick = (i: number) => rows()[i].querySelector<HTMLInputElement>('.video input[type=checkbox]');
    expect(tick(2)!.checked).toBe(true);
    expect(tick(3)!.checked).toBe(false);
    expect(tick(4)).toBeNull();
    expect(rows()[4].textContent).toContain('not found');
    const choices = rows()[3].querySelectorAll('.choices > div');
    expect(choices.length).toBe(3);
    expect(choices[1].textContent).toContain('Video v3b · Channel · 3:10');
    expect(choices[1].querySelector('a')!.href).toBe('https://www.youtube.com/watch?v=v3b');
    // It stays in the Copy and CSV list.
    expect(root.querySelector('.missing-list')!.textContent).toContain('Five');

    expect(starting('Download selected (1)')).toBeDefined();
    choices[1].querySelector('input')!.click();
    fixture.detectChanges();
    starting('Download selected (2)').click();
    expect(http.expectOne('api/import/job1/download').request.body).toEqual({
      songs: [
        { index: 2, video_id: 'v2' },
        { index: 3, video_id: 'v3b' },
      ],
    });
  });

  it('Spotify: cancels the search and keeps what was found', () => {
    search();
    press('Cancel');
    http.expectOne('api/import/job1/search/cancel').flush({ ok: true });
    finishSearch(RESULTS.slice(0, 1), null, { stopped: true });
    expect(text()).toContain('The search was stopped after 1 of 3 songs.');
    expect(text()).toContain('1 found, 0 unsure, 0 not found.');
    expect(starting('Find missing (2)').disabled).toBe(false);
  });

  it('Spotify: says so when YouTube refuses, and keeps what was found', () => {
    search();
    finishSearch(RESULTS.slice(0, 1), 'YouTube is refusing requests from this server right now.');
    expect(text()).toContain('YouTube is refusing requests');
    expect(starting('Download selected (1)').disabled).toBe(false);
  });

  it('checks again without losing choices', () => {
    review([], MANY);
    // Untick a certain match; tick the second choice of an uncertain one.
    rows()[0].querySelector('input')!.click();
    const select = rows()[1].querySelector('select')!;
    select.value = '1';
    select.dispatchEvent(new Event('change'));
    rows()[1].querySelector('input')!.click();
    fixture.detectChanges();

    press('Check again');
    http.expectOne('api/import/job1/check-again').flush({ ...JOB, rows: undefined, state: 'matching' });
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').flush({
      ...MANY,
      rows: [
        MANY.rows[0],
        { ...MANY.rows[1], candidates: [candidate('n', 0.8), candidate('b', 0.72), candidate('c', 0.65)] },
        { ...MANY.rows[2], status: 'matched', candidates: [candidate('new', 0.99)] },
        MANY.rows[3],
        MANY.rows[4],
      ],
    });
    fixture.detectChanges();

    expect(ticks()).toEqual([false, true, true, false, false]);
    expect(rows()[1].querySelector('select')!.value).toBe('2');
    expect(text()).toContain('1 more song is in the library now.');
    press('Create playlist');
    expect(http.expectOne('api/import/job1/create').request.body.song_ids).toEqual(['c', 'new']);
  });

  it('keeps the review when checking again fails', () => {
    review();
    press('Check again');
    http.expectOne('api/import/job1/check-again').flush({});
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').flush({ ...JOB, error: 'Navidrome is unreachable right now.' });
    fixture.detectChanges();
    expect(text()).toContain('Navidrome is unreachable right now.');
    expect(ticks()).toEqual([true, false, false]);
    expect(button('Check again').disabled).toBe(false);
  });
});
