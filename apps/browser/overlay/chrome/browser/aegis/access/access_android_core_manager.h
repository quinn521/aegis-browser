// Copyright 2026 GCSA
// Browser-owned manager for Android's in-process Xray C ABI
// (libaegis_android_access_core.so) enforcing the 4-stage loopback lease:
//   Prepare (paused TCP_CLOSE reservation + upstream 204 check) ->
//   Activate (after NetworkService registration ACK) ->
//   Verify (periodic authenticated 204 probe) ->
//   RevokeForwarding (retain bound port) -> Stop/Destroy (after removal ACK).
#ifndef CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ANDROID_CORE_MANAGER_H_
#define CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ANDROID_CORE_MANAGER_H_

#include <cstdint>
#include <memory>
#include <optional>
#include <string>

#include "base/functional/callback.h"
#include "base/memory/raw_ptr.h"
#include "base/threading/sequence_bound.h"
#include "base/threading/thread.h"
#include "base/time/time.h"
#include "components/aegis_access/access_proxy_route_adapter.h"
#include "net/base/auth.h"

namespace aegis::access {

struct AegisAndroidCoreApi {
  uint64_t (*create)() = nullptr;
  int (*start)(uint64_t id, const char* config, int size) = nullptr;
  int (*is_running)(uint64_t id) = nullptr;
  int64_t (*dial)(uint64_t id,
                  const char* host,
                  int length,
                  uint16_t port) = nullptr;
  int (*read)(uint64_t id, int64_t stream, char* output, int capacity) = nullptr;
  int (*write)(uint64_t id,
               int64_t stream,
               const char* input,
               int size) = nullptr;
  int (*close_stream)(uint64_t id, int64_t stream) = nullptr;
  int (*prepare_authenticated_http_loopback)(uint64_t id,
                                             uint16_t requested_port,
                                             const char* username,
                                             int username_length,
                                             const char* password,
                                             int password_length) = nullptr;
  int (*activate_loopback)(uint64_t id,
                           uint32_t remaining_milliseconds) = nullptr;
  int (*revoke_loopback)(uint64_t id) = nullptr;
  int (*destroy)(uint64_t id) = nullptr;

  bool IsComplete() const {
    return create && start && is_running && dial && read && write &&
           close_stream && prepare_authenticated_http_loopback &&
           activate_loopback && revoke_loopback && destroy;
  }
};

class ScopedAndroidCoreApiForTesting {
 public:
  explicit ScopedAndroidCoreApiForTesting(const AegisAndroidCoreApi* api);
  ~ScopedAndroidCoreApiForTesting();

  ScopedAndroidCoreApiForTesting(const ScopedAndroidCoreApiForTesting&) =
      delete;
  ScopedAndroidCoreApiForTesting& operator=(
      const ScopedAndroidCoreApiForTesting&) = delete;

 private:
  raw_ptr<const AegisAndroidCoreApi> previous_ = nullptr;
};

struct AccessAndroidLoopbackReady {
  bool ready = false;
  uint16_t port = 0;
  std::string registration_id;
  std::optional<net::AuthCredentials> local_credentials;
  std::string error;
  aegis_access::RegisteredProxyTransport transport =
      aegis_access::RegisteredProxyTransport::kInvalid;
};

class AccessAndroidCoreManager {
 public:
  explicit AccessAndroidCoreManager(std::string subscription_outbound_json);
  ~AccessAndroidCoreManager();

  AccessAndroidCoreManager(const AccessAndroidCoreManager&) = delete;
  AccessAndroidCoreManager& operator=(const AccessAndroidCoreManager&) = delete;

  // Stage 1: Starts the Xray runtime, reserves a paused 127.0.0.1 HTTP
  // loopback socket with per-session random RFC 7617 Basic credentials, and
  // validates upstream connectivity directly through the core handle before
  // exposing the port.
  void Prepare(base::OnceCallback<void(AccessAndroidLoopbackReady)> completion);

  // Stage 3: Opens the reserved loopback socket after NetworkService
  // acknowledges the route and credentials, arming the bounded lease timer.
  void Activate(base::TimeDelta remaining_lease,
                base::OnceCallback<void(bool)> completion);

  // Periodic health check through the active authenticated 127.0.0.1 proxy.
  void Verify(base::OnceCallback<void(AccessAndroidLoopbackReady)> completion);

  // Stage 4a: Immediately revokes loopback credentials and active tunnels while
  // keeping the bound 127.0.0.1 port held until Stop() runs after NetworkService
  // acknowledges removal.
  void RevokeForwarding(base::OnceClosure completion);

  // Stage 4b: Revokes if needed and destroys the core handle, releasing the
  // bound loopback port.
  void Stop(base::OnceClosure completion);

  void SetStoppedCallback(base::RepeatingCallback<void(std::string)> callback);

  using UpstreamProbeForTesting =
      base::RepeatingCallback<bool(const AegisAndroidCoreApi& api,
                                   uint64_t core_id)>;
  using LoopbackProbeForTesting =
      base::RepeatingCallback<bool(uint16_t port,
                                   const net::AuthCredentials& credentials)>;
  void SetUpstreamProbeForTesting(UpstreamProbeForTesting probe);
  void SetLoopbackProbeForTesting(LoopbackProbeForTesting probe);

 private:
  class Worker;

  std::unique_ptr<base::Thread> thread_;
  base::SequenceBound<Worker> worker_;
};

}  // namespace aegis::access

#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ANDROID_CORE_MANAGER_H_
