package main

import (
	"io"
	"os"
	"time"

	"golang.org/x/sys/unix"
)

// Android uses Linux's boot-time clock, which keeps counting while the
// device is suspended. The nonblocking descriptor lets Go park the read
// and interrupt it when the owner revokes the listener.
func startLoopbackExpiry(deadline time.Time, expired func()) (func(), error) {
	fd, err := unix.TimerfdCreate(unix.CLOCK_BOOTTIME, unix.TFD_CLOEXEC|unix.TFD_NONBLOCK)
	if err != nil {
		return nil, err
	}
	file := os.NewFile(uintptr(fd), "Access lease timer")
	var bootNow unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_BOOTTIME, &bootNow); err != nil {
		file.Close()
		return nil, err
	}
	remaining := min(time.Until(deadline), time.Until(deadline.Round(0)))
	if remaining <= 0 {
		file.Close()
		return nil, os.ErrDeadlineExceeded
	}
	value := unix.ItimerSpec{Value: unix.NsecToTimespec(bootNow.Nano() + remaining.Nanoseconds())}
	if err := unix.TimerfdSettime(fd, unix.TFD_TIMER_ABSTIME, &value, nil); err != nil {
		file.Close()
		return nil, err
	}
	go func() {
		defer file.Close()
		var events [8]byte
		if _, err := io.ReadFull(file, events[:]); err == nil {
			expired()
		}
	}()
	return func() { file.Close() }, nil
}
