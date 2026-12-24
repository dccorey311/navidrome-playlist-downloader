import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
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

  beforeEach(async () => {
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', undefined); // follow the job by asking
    TestBed.configureTestingModule({
      imports: [ImportTabComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ImportTabComponent);
    root = fixture.nativeElement;
    fixture.detectChanges();
  });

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
  const text = () => root.textContent!.replace(/\s+/g, ' ');

  const match = () => {
    fixture.componentInstance.url = ' https://open.spotify.com/playlist/x ';
    fixture.componentInstance.startImport();
    const request = http.expectOne('api/import');
    expect(request.request.body).toEqual({ url: 'https://open.spotify.com/playlist/x' });
    request.flush({ ...JOB, rows: undefined, state: 'fetching', total: 0, done: 0 });
    fixture.detectChanges();
  };
  const review = (playlists: object[] = []) => {
    match();
    vi.advanceTimersByTime(0);
    http.expectOne('api/import/job1').flush({ ...JOB, rows: undefined });
    http.expectOne('api/import/job1').flush(JOB);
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

  it('ticks only certain matches, counts, filters and ticks in bulk', () => {
    review();
    expect(text()).toContain('Only the first songs were read.');
    expect(ticks()).toEqual([true, false, false]);
    expect(rows()[2].querySelector('input')!.disabled).toBe(true);
    expect(text()).toContain('1 matched1 uncertain1 missing1 selected');

    rows()[1].querySelector('input')!.click();
    fixture.detectChanges();
    expect(text()).toContain('2 selected');
    press('Untick all uncertain');
    expect(ticks()).toEqual([true, false, false]);
    rows()[0].querySelector('input')!.click();
    fixture.detectChanges();
    expect(button('Create playlist').disabled).toBe(true);
    press('Tick all matched');
    expect(ticks()).toEqual([true, false, false]);

    press('Uncertain');
    expect(rows().length).toBe(1);
    press('All');
    expect(rows().length).toBe(3);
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
    expect(blobs[0][0]).toBe('"title","artists","album"\r\n"\'=Three","Band, Guest","LP"\r\n');
  });
});
