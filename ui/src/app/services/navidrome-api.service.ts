import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { Observable, map, switchMap, takeWhile, timer } from 'rxjs';

export interface SourceTrack {
  title: string;
  artists: string[];
  album: string;
  duration_ms: number | null;
}

export interface Candidate {
  id: string;
  title: string;
  artist: string;
  album: string;
  duration_s: number;
  score: number;
}

export type MatchStatus = 'matched' | 'uncertain' | 'missing';

export interface ImportRow {
  index: number;
  source: SourceTrack;
  status: MatchStatus;
  candidates: Candidate[];
}

/** What every background job reports while it runs. */
export interface JobProgress {
  id: string;
  state: string;
  total: number;
  done: number;
  error: string | null;
}

export interface ImportJob extends JobProgress {
  playlist_name: string;
  source: string;
  warnings: string[];
  /** Only once the state is 'done'. */
  rows?: ImportRow[];
}

export interface CreatedPlaylist {
  id: string;
  name: string;
  added: number;
  url: string;
}

export interface PlaylistSummary {
  id: string;
  name: string;
  song_count: number;
  duration_s: number;
  public: boolean;
  url: string;
}

export interface PlaylistTrack {
  index: number;
  id: string;
  title: string;
  artist: string;
  album: string;
  duration_s: number;
}

export interface PlaylistDetail extends PlaylistSummary {
  tracks: PlaylistTrack[];
}

const part = encodeURIComponent;
const running = (job: JobProgress) => job.state !== 'done' && job.state !== 'error';

/** The API behind the Import playlist and My playlists tabs. */
@Injectable({ providedIn: 'root' })
export class NavidromeApi {
  private http = inject(HttpClient);

  startImport(url: string) {
    return this.http.post<ImportJob>('api/import', { url });
  }

  importJob(id: string) {
    return this.http.get<ImportJob>(`api/import/${part(id)}`);
  }

  followImport(id: string): Observable<ImportJob> {
    return this.follow<ImportJob>(`api/import/${part(id)}`);
  }

  createPlaylist(
    jobId: string,
    body: { name: string; song_ids: string[]; public: boolean; append_to: string | null },
  ) {
    return this.http.post<CreatedPlaylist>(`api/import/${part(jobId)}/create`, body);
  }

  playlists(): Observable<PlaylistSummary[]> {
    return this.http
      .get<{ playlists: PlaylistSummary[] }>('api/playlists')
      .pipe(map((reply) => reply.playlists));
  }

  playlist(id: string) {
    return this.http.get<PlaylistDetail>(`api/playlists/${part(id)}`);
  }

  updatePlaylist(id: string, change: { name?: string; public?: boolean }) {
    return this.http.patch(`api/playlists/${part(id)}`, change);
  }

  removeTracks(id: string, entries: { index: number; id: string }[]) {
    return this.http.post(`api/playlists/${part(id)}/remove`, { entries });
  }

  reorder(id: string, songIds: string[]) {
    return this.http.put(`api/playlists/${part(id)}/tracks`, { song_ids: songIds });
  }

  deletePlaylist(id: string) {
    return this.http.delete(`api/playlists/${part(id)}`);
  }

  /** A job's progress until it finishes: as it happens, or by asking when a proxy blocks that. */
  private follow<T extends JobProgress>(path: string): Observable<T> {
    const poll = timer(0, 1000).pipe(switchMap(() => this.http.get<T>(path)));
    const live = new Observable<T>((subscriber) => {
      if (!window.EventSource) {
        return poll.subscribe(subscriber);
      }
      const source = new EventSource(`${path}/events`);
      source.onmessage = (message) => subscriber.next(JSON.parse(message.data));
      source.onerror = () => {
        source.close();
        subscriber.add(poll.subscribe(subscriber));
      };
      return () => source.close();
    });
    return live.pipe(takeWhile((job) => running(job), true));
  }
}
