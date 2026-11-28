//go:build !linux

package main

import "time"

type loopbackDeadline time.Time

func newLoopbackDeadline(remaining time.Duration) (loopbackDeadline, error) {
	return loopbackDeadline(time.Now().Add(remaining)), nil
}

func (d loopbackDeadline) active() bool {
	return time.Now().Before(time.Time(d))
}

func (d loopbackDeadline) startTimer(expired func()) (func(), error) {
	timer := time.AfterFunc(time.Until(time.Time(d)), expired)
	return func() { timer.Stop() }, nil
}
