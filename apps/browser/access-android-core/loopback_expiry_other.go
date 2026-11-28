//go:build !linux

package main

import "time"

func startLoopbackExpiry(deadline time.Time, expired func()) (func(), error) {
	timer := time.AfterFunc(time.Until(deadline), expired)
	return func() { timer.Stop() }, nil
}
