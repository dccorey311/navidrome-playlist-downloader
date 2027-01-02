import { HttpClient, provideHttpClient, withInterceptors } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { SwUpdate } from '@angular/service-worker';
import { Subject } from 'rxjs';
import { App } from './app';
import { MeTubeSocket } from './services/metube-socket.service';
import { SessionService, sessionInterceptor } from './services/session.service';

class SocketStub {
  subjects: Record<string, Subject<unknown>> = {};
  connect = vi.fn();
  disconnect = vi.fn();

  fromEvent(name: string) {
    return (this.subjects[name] ??= new Subject());
  }
}

const LOGGED_IN = {
  authenticated: true,
  username: 'corey',
  csrf_token: 'token-1',
  max_tracks: 500,
  navidrome_url: 'https://music.example',
};

describe('App', () => {
  let http: HttpTestingController;
  let socket: SocketStub;
  let fixture: ComponentFixture<App>;
  let root: HTMLElement;
  let versions: Subject<{ type: string }>;
  let checkForUpdate: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    location.hash = '';
    vi.spyOn(window, 'scrollTo').mockImplementation(() => undefined);
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }),
    });
    socket = new SocketStub();
    versions = new Subject();
    checkForUpdate = vi.fn().mockResolvedValue(false);
    TestBed.configureTestingModule({
      imports: [App],
      providers: [
        provideHttpClient(withInterceptors([sessionInterceptor])),
        provideHttpClientTesting(),
        { provide: MeTubeSocket, useValue: socket },
        { provide: SwUpdate, useValue: { isEnabled: true, versionUpdates: versions, checkForUpdate } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(App);
    root = fixture.nativeElement;
    fixture.detectChanges();
  });

  const start = (session: unknown) => {
    http.expectOne('api/session').flush(session as object);
    fixture.detectChanges();
  };
  const go = (hash: string) => {
    location.hash = hash;
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    fixture.detectChanges();
  };
  const button = (text: string) =>
    Array.from(root.querySelectorAll('button')).find((b) => b.textContent?.trim() === text)!;
  const type = (name: string, value: string) => {
    const input = root.querySelector<HTMLInputElement>(`input[name=${name}]`)!;
    input.value = value;
    input.dispatchEvent(new Event('input'));
  };

  it('offers to reload once a new version is ready', () => {
    versions.next({ type: 'VERSION_DETECTED' });
    fixture.detectChanges();
    expect(root.textContent).not.toContain('new version');
    versions.next({ type: 'VERSION_READY' });
    fixture.detectChanges();
    expect(root.textContent).toContain("There's a new version of this app.");
    expect(button('Reload')).toBeTruthy();
  });

  it('looks for a new version after each login, which a restart of the server asks for', () => {
    start({ authenticated: false });
    expect(checkForUpdate).not.toHaveBeenCalled();
    const session = TestBed.inject(SessionService);
    const info = { username: 'corey', csrf_token: 't', max_tracks: 1, navidrome_url: '' };
    session.info.set(info);
    fixture.detectChanges();
    expect(checkForUpdate).toHaveBeenCalledTimes(1);
    session.expire();
    fixture.detectChanges();
    session.info.set({ ...info });
    fixture.detectChanges();
    expect(checkForUpdate).toHaveBeenCalledTimes(2);
  });

  it('is dark unless told otherwise', () => {
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('dark');
  });

  it('shows only the login page, and opens no connection, until somebody logs in', () => {
    expect(root.querySelector('app-login')).toBeNull();
    start({ authenticated: false });

    expect(root.querySelector('app-login')).not.toBeNull();
    expect(root.querySelector('app-shell')).toBeNull();
    expect(socket.connect).not.toHaveBeenCalled();
    http.verify();
  });

  it('logs in, and says so when the password is wrong', async () => {
    start({ authenticated: false });
    await fixture.whenStable();
    type('username', 'corey');
    type('password', 'nope');
    button('Log in').click();
    http
      .expectOne('api/login')
      .flush({ error: 'Wrong username or password.' }, { status: 401, statusText: 'Unauthorized' });
    fixture.detectChanges();
    expect(root.querySelector('[role=alert]')?.textContent).toContain('Wrong username or password.');

    type('password', 'right');
    button('Log in').click();
    const request = http.expectOne('api/login');
    expect(request.request.body).toEqual({ username: 'corey', password: 'right' });
    request.flush(LOGGED_IN);
    fixture.detectChanges();

    expect(root.querySelector('app-login')).toBeNull();
    expect(root.querySelector('.username')?.textContent).toBe('corey');
    expect(socket.connect).toHaveBeenCalledTimes(1);
  });

  it('sends the token with changes, and returns to the login page when the session is gone', () => {
    start(LOGGED_IN);
    TestBed.inject(HttpClient)
      .post('add', { url: 'u' })
      .subscribe({ error: () => undefined });
    const request = http.expectOne('add');
    expect(request.request.headers.get('X-CSRF-Token')).toBe('token-1');

    request.flush({ error: 'Log in again.' }, { status: 401, statusText: 'Unauthorized' });
    fixture.detectChanges();

    expect(root.querySelector('app-login')).not.toBeNull();
    expect(root.querySelector('app-login [role=status]')?.textContent).toContain(
      'Log in again. Your import and the downloads are still there.',
    );
    expect(socket.disconnect).toHaveBeenCalled();
  });

  it('fetches the new token when another tab has logged in again', () => {
    start(LOGGED_IN);
    let reply: unknown;
    TestBed.inject(HttpClient)
      .post('add', { url: 'u' })
      .subscribe((r) => (reply = r));
    http
      .expectOne('add')
      .flush({ error: 'Security token missing.' }, { status: 403, statusText: 'Forbidden' });
    http.expectOne('api/session').flush({ ...LOGGED_IN, csrf_token: 'token-2' });
    const again = http.expectOne('add');
    expect(again.request.headers.get('X-CSRF-Token')).toBe('token-2');
    again.flush({ status: 'ok' });
    expect(reply).toEqual({ status: 'ok' });
  });

  it('logs out', () => {
    start(LOGGED_IN);
    button('Log out').click();
    http.expectOne('api/logout').flush({ ok: true });
    fixture.detectChanges();
    expect(root.querySelector('app-login')).not.toBeNull();
  });

  it('hangs on to the connection only while there is a session', () => {
    start(LOGGED_IN);
    socket.subjects['disconnect'].next('transport close');
    http.expectNone('api/session');

    socket.subjects['disconnect'].next('io server disconnect');
    http.expectOne('api/session').flush(LOGGED_IN);
    expect(socket.connect).toHaveBeenCalledTimes(2);

    socket.subjects['disconnect'].next('io server disconnect');
    http.expectOne('api/session').flush({ authenticated: false });
    fixture.detectChanges();
    expect(root.querySelector('app-login')).not.toBeNull();
    expect(socket.connect).toHaveBeenCalledTimes(2);
  });

  it('has three tabs, opened by their address', () => {
    start(LOGGED_IN);
    const tabs = Array.from(root.querySelectorAll<HTMLAnchorElement>('nav a'));
    expect(tabs.map((tab) => tab.textContent)).toEqual(['Download', 'Import playlist', 'My playlists']);
    const shown = () =>
      ['app-download-tab', 'app-import-tab', 'app-playlists-tab'].filter((name) => {
        const tab = root.querySelector<HTMLElement>(name);
        return tab && !tab.hidden;
      });
    expect(shown()).toEqual(['app-download-tab']);
    go('#/import');
    expect(shown()).toEqual(['app-import-tab']);
    expect(root.querySelector('nav .active')?.textContent).toBe('Import playlist');

    // The tab leads back to the review, wherever one looked in between.
    go('#/review');
    go('#/playlists');
    expect(shown()).toEqual(['app-playlists-tab']);
    http.expectOne('api/playlists').flush({ playlists: [] });
    expect(tabs[1].getAttribute('href')).toBe('#/review');

    go('#/playlists/abc');
    http.expectOne('api/playlists/abc');
  });

  it('shows in the navbar who else is using the importer', () => {
    vi.useFakeTimers();
    start(LOGGED_IN);
    const tab = () => root.querySelectorAll('nav a')[1].textContent!.replace(/\s+/g, ' ').trim();
    const answer = (holder: string | null, mine: boolean) => {
      http.expectOne('api/importer').flush({ holder, mine });
      fixture.detectChanges();
    };
    vi.advanceTimersByTime(0);
    answer('bob', false);
    expect(tab()).toBe('Import playlist bob');
    vi.advanceTimersByTime(5000);
    answer('corey', true);
    expect(tab()).toBe('Import playlist');

    button('Log out').click();
    http.expectOne('api/logout').flush({ ok: true });
    fixture.detectChanges();
    vi.advanceTimersByTime(20_000);
    http.expectNone('api/importer');
    vi.useRealTimers();
  });

  it('counts downloads in the navbar', () => {
    start(LOGGED_IN);
    const item = (url: string, status: string, speed = 0) => [url, { url, title: url, status, speed }];
    socket.subjects['all'].next(
      JSON.stringify([
        [item('a', 'downloading', 1024), item('b', 'postprocessing'), item('c', 'queued')],
        [item('d', 'finished'), item('e', 'error')],
      ]),
    );
    fixture.detectChanges();
    const metrics = root.querySelector('.download-metrics')!.textContent;
    expect(metrics).toContain('2 downloading');
    expect(metrics).toContain('1 queued');
    expect(metrics).toContain('1 completed');
    expect(metrics).toContain('1 failed');
  });

  it('shows the versions and the source link in the footer', () => {
    start(LOGGED_IN);
    socket.subjects['connect'].next(undefined);
    http.expectOne('version').flush({ 'yt-dlp': '2026.10.01', version: 'abc1234' });
    fixture.detectChanges();
    const footer = root.querySelector('footer')!;
    expect(footer.textContent).toContain('2026.10.01');
    expect(footer.textContent).toContain('abc1234');
    expect(footer.querySelector('a')?.href).toBe(
      'https://github.com/dccorey311/navidrome-playlist-downloader',
    );
  });
});
