import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { PlaylistsTabComponent } from './playlists-tab.component';

const track = (index: number, id: string) => ({
  index,
  id,
  title: `Song ${id}`,
  artist: 'Band',
  album: '',
  duration_s: 60,
});
const DETAIL = {
  id: 'p/1',
  name: 'Mix',
  song_count: 3,
  duration_s: 180,
  public: false,
  url: 'https://music.example/p1',
  tracks: [track(0, 'a'), track(1, 'b'), track(2, 'a')],
};

describe('PlaylistsTabComponent', () => {
  let http: HttpTestingController;
  let fixture: ComponentFixture<PlaylistsTabComponent>;
  let root: HTMLElement;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [PlaylistsTabComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(PlaylistsTabComponent);
    root = fixture.nativeElement;
  });

  const button = (text: string) =>
    Array.from(root.querySelectorAll('button')).find((b) => b.textContent?.trim() === text)!;
  const press = (element: HTMLElement) => {
    element.click();
    fixture.detectChanges();
  };
  const url = 'api/playlists/p%2F1';
  const open = () => {
    fixture.componentRef.setInput('playlistId', 'p/1');
    fixture.detectChanges();
    http.expectOne(url).flush(DETAIL);
    fixture.detectChanges();
  };
  const reloaded = () => {
    http.expectOne({ method: 'GET', url }).flush(DETAIL);
    fixture.detectChanges();
  };
  const boxes = () => root.querySelectorAll<HTMLInputElement>('.track input');

  it('lists the playlists', () => {
    fixture.detectChanges();
    http.expectOne('api/playlists').flush({ playlists: [{ ...DETAIL, public: true }] });
    fixture.detectChanges();
    const link = root.querySelector('a')!;
    expect(link.getAttribute('href')).toBe('#/playlists/p%2F1');
    expect(link.textContent!.replace(/\s+/g, ' ')).toContain('3 tracks · 3:00 · public');
  });

  it('says so when there are none, or when Navidrome is away', () => {
    fixture.detectChanges();
    http.expectOne('api/playlists').flush({ playlists: [] });
    fixture.detectChanges();
    expect(root.textContent).toContain("You don't have any playlists yet.");

    fixture.componentRef.setInput('playlistId', 'x');
    fixture.detectChanges();
    http
      .expectOne('api/playlists/x')
      .flush({ error: 'Playlist not found.' }, { status: 404, statusText: 'Not Found' });
    fixture.detectChanges();
    expect(root.querySelector('[role=alert]')?.textContent).toBe('Playlist not found.');
  });

  it('removes the ticked songs by position, so a repeated song keeps its other copy', () => {
    open();
    expect(button('Remove selected').disabled).toBe(true);
    press(boxes()[2]);
    press(button('Remove selected'));
    const request = http.expectOne(`${url}/remove`);
    expect(request.request.body).toEqual({ entries: [{ index: 2, id: 'a' }] });
    request.flush({ removed: 1 });
    reloaded();
    expect(button('Remove selected').disabled).toBe(true);
  });

  it('removes songs once when the button is pressed twice', () => {
    open();
    press(boxes()[0]);
    const remove = button('Remove selected');
    remove.click();
    remove.click();
    http
      .expectOne(`${url}/remove`)
      .flush({ error: 'Navidrome is unreachable.' }, { status: 502, statusText: 'Bad Gateway' });
    fixture.detectChanges();
    expect(boxes()[0].checked).toBe(true);
  });

  it('reorders, and removes nothing until the order is saved', () => {
    open();
    expect(button('Save order').disabled).toBe(true);
    press(root.querySelectorAll<HTMLElement>('[aria-label="Move down"]')[0]);
    press(boxes()[0]);
    expect(button('Remove selected').disabled).toBe(true);
    press(button('Save order'));
    const request = http.expectOne(`${url}/tracks`);
    expect(request.request.method).toBe('PUT');
    expect(request.request.body).toEqual({ song_ids: ['b', 'a', 'a'] });
    request.flush({ ok: true });
    reloaded();
    expect(button('Save order').disabled).toBe(true);
  });

  it('keeps an order that is not saved yet when the name or the visibility changes', () => {
    open();
    press(root.querySelectorAll<HTMLElement>('[aria-label="Move down"]')[0]);
    root.querySelector<HTMLInputElement>('[aria-label="Playlist name"]')!.value = 'New';
    press(button('Rename'));
    http.expectOne({ method: 'PATCH', url }).flush({ ok: true });
    press(root.querySelector<HTMLElement>('.add-url-box input[type=checkbox]')!);
    http.expectOne({ method: 'PATCH', url }).flush({ ok: true });
    http.match({ method: 'GET', url }).forEach((request) => request.flush(DETAIL));
    fixture.detectChanges();
    expect(fixture.componentInstance.detail()).toMatchObject({ name: 'New', public: true });
    press(button('Save order'));
    expect(http.expectOne(`${url}/tracks`).request.body).toEqual({ song_ids: ['b', 'a', 'a'] });
  });

  it('renames and changes who can see it', () => {
    open();
    const name = root.querySelector<HTMLInputElement>('[aria-label="Playlist name"]')!;
    name.value = '  ';
    press(button('Rename'));
    expect(root.querySelector('[role=alert]')?.textContent).toBe('Please enter a name.');
    name.value = ' New ';
    press(button('Rename'));
    let request = http.expectOne({ method: 'PATCH', url });
    expect(request.request.body).toEqual({ name: 'New' });
    request.flush({ ok: true });
    reloaded();

    press(root.querySelector<HTMLElement>('.add-url-box input[type=checkbox]')!);
    request = http.expectOne({ method: 'PATCH', url });
    expect(request.request.body).toEqual({ public: true });
  });

  it('deletes only when confirmed', () => {
    open();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    press(button('Delete playlist'));
    http.expectNone({ method: 'DELETE', url });
    expect(confirm).toHaveBeenCalledWith('Delete the playlist "Mix"? This can\'t be undone.');

    confirm.mockReturnValue(true);
    press(button('Delete playlist'));
    http.expectOne({ method: 'DELETE', url }).flush({ ok: true });
    expect(location.hash).toBe('#/playlists');
  });
});
