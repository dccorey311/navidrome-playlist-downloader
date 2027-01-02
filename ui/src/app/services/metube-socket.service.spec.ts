import { ApplicationRef } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { MeTubeSocket } from './metube-socket.service';

describe('MeTubeSocket', () => {
  it('passes events on without rendering the whole page for each one', () => {
    const tick = vi.spyOn(TestBed.inject(ApplicationRef), 'tick');
    const socket = TestBed.inject(MeTubeSocket);
    const seen: unknown[] = [];
    socket.fromEvent('cleared').subscribe((id) => seen.push(id));
    for (let i = 0; i < 100; i++) {
      socket.listeners('cleared').forEach((listener) => listener(i));
    }
    expect(seen.length).toBe(100);
    expect(tick).not.toHaveBeenCalled();
  });
});
