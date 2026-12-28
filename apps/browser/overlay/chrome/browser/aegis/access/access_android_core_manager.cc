// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_android_core_manager.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdint>
#include <limits>
#include <memory>
#include <string_view>
#include <utility>

#include "base/functional/bind.h"
#include "base/functional/callback_helpers.h"
#include "base/memory/raw_ptr.h"
#include "base/memory/weak_ptr.h"
#include "base/no_destructor.h"
#include "base/numerics/safe_conversions.h"
#include "base/strings/string_number_conversions.h"
#include "base/strings/string_util.h"
#include "base/strings/utf_string_conversions.h"
#include "base/synchronization/lock.h"
#include "base/task/bind_post_task.h"
#include "base/task/sequenced_task_runner.h"
#include "base/task/thread_pool.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "base/uuid.h"
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "components/aegis_access/access_android_loopback_lease.h"
#include "net/base/load_flags.h"
#include "net/base/net_errors.h"
#include "net/base/network_handle.h"
#include "net/http/http_auth_scheme.h"
#include "net/proxy_resolution/proxy_config.h"
#include "net/proxy_resolution/proxy_config_service_fixed.h"
#include "net/traffic_annotation/network_traffic_annotation.h"
#include "net/url_request/url_request.h"
#include "net/url_request/url_request_context.h"
#include "net/url_request/url_request_context_builder.h"
#include "openssl/bio.h"
#include "openssl/err.h"
#include "openssl/mem.h"
#include "openssl/ssl.h"
#include "url/gurl.h"

#if BUILDFLAG(IS_ANDROID)
#include <dlfcn.h>
#endif
#if BUILDFLAG(IS_ANDROID) || BUILDFLAG(IS_LINUX)
#include <time.h>
#endif

namespace aegis::access {
namespace {

constexpr char kCanaryHost[] = "connectivitycheck.platform.hicloud.com";
constexpr uint16_t kCanaryPort = 443;
constexpr char kCanaryUrl[] =
    "https://connectivitycheck.platform.hicloud.com/generate_204";
constexpr base::TimeDelta kProbeTimeout = base::Seconds(15);

constexpr auto kCanaryAnnotation = net::DefineNetworkTrafficAnnotation(
    "aegis_access_android_loopback_canary", R"(
      semantics {
        sender: "Aegis Access Android loopback"
        description: "Validates authenticated loopback forwarding for a managed account node."
        trigger: "Account node activation or periodic 30s health probe on DEV/Alpha/Beta builds."
        data: "A fixed HTTPS 204 connectivity probe and process-local Basic loopback credentials. No browsing URL or cookies."
        destination: OTHER
        destination_other: "Huawei connectivity check endpoint"
      }
      policy {
        cookies_allowed: NO
        setting: "Sign out of Aegis Link or switch Website Acceleration to Manual."
        policy_exception_justification: "Connectivity verification for user-enabled account proxy."
      })");

struct ApiRegistry {
  base::Lock lock;
  raw_ptr<const AegisAndroidCoreApi> override_for_testing GUARDED_BY(lock) =
      nullptr;
};

ApiRegistry& GetApiRegistry() {
  static base::NoDestructor<ApiRegistry> registry;
  return *registry;
}

#if BUILDFLAG(IS_ANDROID)
const AegisAndroidCoreApi* LoadProductionAndroidCoreApi() {
  static const AegisAndroidCoreApi api = [] {
    AegisAndroidCoreApi loaded;
    void* handle = dlopen("libaegis_android_access_core.so", RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
      return loaded;
    }
    loaded.create = reinterpret_cast<uint64_t (*)()>(
        dlsym(handle, "AegisAndroidCoreCreate"));
    loaded.start = reinterpret_cast<int (*)(uint64_t, const char*, int)>(
        dlsym(handle, "AegisAndroidCoreStart"));
    loaded.is_running = reinterpret_cast<int (*)(uint64_t)>(
        dlsym(handle, "AegisAndroidCoreIsRunning"));
    loaded.dial =
        reinterpret_cast<int64_t (*)(uint64_t, const char*, int, uint16_t)>(
            dlsym(handle, "AegisAndroidCoreDial"));
    loaded.read = reinterpret_cast<int (*)(uint64_t, int64_t, char*, int)>(
        dlsym(handle, "AegisAndroidCoreRead"));
    loaded.write =
        reinterpret_cast<int (*)(uint64_t, int64_t, const char*, int)>(
            dlsym(handle, "AegisAndroidCoreWrite"));
    loaded.close_stream = reinterpret_cast<int (*)(uint64_t, int64_t)>(
        dlsym(handle, "AegisAndroidCoreCloseStream"));
    loaded.prepare_authenticated_http_loopback =
        reinterpret_cast<int (*)(uint64_t, uint16_t, const char*, int,
                                 const char*, int)>(
            dlsym(handle, "AegisAndroidCorePrepareAuthenticatedHTTPLoopback"));
    loaded.activate_loopback = reinterpret_cast<int (*)(uint64_t, uint32_t)>(
        dlsym(handle, "AegisAndroidCoreActivateLoopback"));
    loaded.revoke_loopback = reinterpret_cast<int (*)(uint64_t)>(
        dlsym(handle, "AegisAndroidCoreRevokeLoopback"));
    loaded.destroy = reinterpret_cast<int (*)(uint64_t)>(
        dlsym(handle, "AegisAndroidCoreDestroy"));
    return loaded;
  }();
  return api.IsComplete() ? &api : nullptr;
}
#endif

const AegisAndroidCoreApi* ResolveAndroidCoreApi() {
  {
    base::AutoLock guard(GetApiRegistry().lock);
    if (GetApiRegistry().override_for_testing) {
      return GetApiRegistry().override_for_testing->IsComplete()
                 ? GetApiRegistry().override_for_testing
                 : nullptr;
    }
  }
#if BUILDFLAG(IS_ANDROID)
  return LoadProductionAndroidCoreApi();
#else
  return nullptr;
#endif
}

constexpr int kMaxAndroidCoreTransfer = 64 * 1024;

struct CoreBioStream {
  AegisAndroidCoreApi api;
  uint64_t core_id = 0;
  int64_t stream_id = 0;
  base::TimeTicks deadline;
};

int CoreBioWrite(BIO* bio, const char* data, int len) {
  auto* stream = static_cast<CoreBioStream*>(BIO_get_data(bio));
  if (!stream || len < 0 || base::TimeTicks::Now() >= stream->deadline) {
    return -1;
  }
  if (len == 0) {
    return 0;
  }
  const int chunk = std::min(len, kMaxAndroidCoreTransfer);
  const int rc =
      stream->api.write(stream->core_id, stream->stream_id, data, chunk);
  if (rc != 0) {
    return -1;
  }
  return chunk;
}

int CoreBioRead(BIO* bio, char* data, int len) {
  auto* stream = static_cast<CoreBioStream*>(BIO_get_data(bio));
  if (!stream || len < 0 || base::TimeTicks::Now() >= stream->deadline) {
    return -1;
  }
  if (len == 0) {
    return 0;
  }
  const int chunk = std::min(len, kMaxAndroidCoreTransfer);
  const int rc =
      stream->api.read(stream->core_id, stream->stream_id, data, chunk);
  return rc < 0 ? -1 : rc;
}

long CoreBioCtrl(BIO*, int cmd, long, void*) {
  return cmd == BIO_CTRL_FLUSH ? 1 : 0;
}

const BIO_METHOD* GetCoreBioMethod() {
  static const BIO_METHOD* method = [] {
    BIO_METHOD* m = BIO_meth_new(BIO_TYPE_SOURCE_SINK, "aegis_android_core");
    BIO_meth_set_write(m, &CoreBioWrite);
    BIO_meth_set_read(m, &CoreBioRead);
    BIO_meth_set_ctrl(m, &CoreBioCtrl);
    return m;
  }();
  return method;
}

bool RunDirectCoreCanarySync(AegisAndroidCoreApi api,
                             uint64_t core_id,
                             base::TimeDelta timeout) {
  const base::TimeTicks deadline = base::TimeTicks::Now() + timeout;
  const int64_t stream_id =
      api.dial(core_id, kCanaryHost, static_cast<int>(sizeof(kCanaryHost) - 1),
               kCanaryPort);
  if (stream_id <= 0) {
    return false;
  }
  const auto probe_done = std::make_shared<std::atomic<bool>>(false);
  base::ScopedClosureRunner close_stream(base::BindOnce(
      [](AegisAndroidCoreApi a, uint64_t cid, int64_t sid,
         std::shared_ptr<std::atomic<bool>> done) {
        done->store(true, std::memory_order_release);
        a.close_stream(cid, sid);
      },
      api, core_id, stream_id, probe_done));
  const base::TimeDelta remaining =
      std::max(base::TimeDelta(), deadline - base::TimeTicks::Now());
  if (remaining.is_zero()) {
    return false;
  }
  // Enforce a hard deadline on blocking TLS handshake / SSL_read calls by
  // closing the Go stream if the probe has not finished in time.
  base::ThreadPool::PostDelayedTask(
      FROM_HERE,
      {base::MayBlock(), base::TaskShutdownBehavior::CONTINUE_ON_SHUTDOWN},
      base::BindOnce(
          [](AegisAndroidCoreApi a, uint64_t cid, int64_t sid,
             std::shared_ptr<std::atomic<bool>> done) {
            if (!done->load(std::memory_order_acquire)) {
              a.close_stream(cid, sid);
            }
          },
          api, core_id, stream_id, probe_done),
      remaining);

  bssl::UniquePtr<SSL_CTX> ctx(SSL_CTX_new(TLS_method()));
  if (!ctx) {
    return false;
  }
#if BUILDFLAG(IS_ANDROID)
  SSL_CTX_load_verify_locations(ctx.get(), nullptr,
                                "/apex/com.android.conscrypt/cacerts");
  SSL_CTX_load_verify_locations(ctx.get(), nullptr,
                                "/system/etc/security/cacerts");
#endif
  SSL_CTX_set_default_verify_paths(ctx.get());
  ERR_clear_error();
  SSL_CTX_set_verify(ctx.get(), SSL_VERIFY_PEER, nullptr);

  CoreBioStream bio_state{api, core_id, stream_id, deadline};
  bssl::UniquePtr<SSL> ssl(SSL_new(ctx.get()));
  if (!ssl || SSL_set_tlsext_host_name(ssl.get(), kCanaryHost) != 1 ||
      SSL_set1_host(ssl.get(), kCanaryHost) != 1) {
    return false;
  }

  bssl::UniquePtr<BIO> bio(BIO_new(GetCoreBioMethod()));
  if (!bio) {
    return false;
  }
  BIO_set_data(bio.get(), &bio_state);
  BIO_set_init(bio.get(), 1);
  // SSL_set_bio takes ownership of |bio|. Release into a local before passing
  // both rbio and wbio so C++ argument evaluation order cannot pass nullptr.
  BIO* raw_bio = bio.release();
  SSL_set_bio(ssl.get(), raw_bio, raw_bio);

  if (SSL_connect(ssl.get()) != 1) {
    return false;
  }
  static constexpr char kHttpGet[] =
      "GET /generate_204 HTTP/1.1\r\n"
      "Host: connectivitycheck.platform.hicloud.com\r\n"
      "Connection: close\r\n\r\n";
  size_t written = 0;
  constexpr size_t kRequestLen = sizeof(kHttpGet) - 1;
  while (written < kRequestLen) {
    const int n =
        SSL_write(ssl.get(), kHttpGet + written, static_cast<int>(kRequestLen - written));
    if (n <= 0) {
      return false;
    }
    written += static_cast<size_t>(n);
  }
  std::array<char, 256> response{};
  size_t total = 0;
  while (total < response.size()) {
    const int n = SSL_read(ssl.get(), response.data() + total,
                           static_cast<int>(response.size() - total));
    if (n <= 0) {
      break;
    }
    total += static_cast<size_t>(n);
    const std::string_view view(response.data(), total);
    const size_t eol = view.find('\n');
    if (eol != std::string_view::npos) {
      const std::string_view status_line = view.substr(0, eol);
      const auto matches_204 = [](std::string_view line,
                                  std::string_view prefix) {
        return line.starts_with(prefix) &&
               (line.size() == prefix.size() || line[prefix.size()] == ' ' ||
                line[prefix.size()] == '\r');
      };
      return matches_204(status_line, "HTTP/1.1 204") ||
             matches_204(status_line, "HTTP/1.0 204");
    }
  }
  return false;
}

base::TimeDelta SystemBootTimeElapsed() {
#if BUILDFLAG(IS_ANDROID) || BUILDFLAG(IS_LINUX)
  struct timespec ts{};
  if (clock_gettime(CLOCK_BOOTTIME, &ts) == 0) {
    return base::Seconds(ts.tv_sec) + base::Nanoseconds(ts.tv_nsec);
  }
#endif
  return base::Time::Now() - base::Time::UnixEpoch();
}

std::string RandomTokenNoColon() {
  return base::Uuid::GenerateRandomV4().AsLowercaseString();
}

void CleanseAndClear(std::string& secret) {
  if (!secret.empty()) {
    OPENSSL_cleanse(secret.data(), secret.size());
    secret.clear();
  }
}

void CleanseAndClearU16(std::u16string& secret) {
  if (!secret.empty()) {
    OPENSSL_cleanse(secret.data(), secret.size() * sizeof(char16_t));
    secret.clear();
  }
}

}  // namespace

ScopedAndroidCoreApiForTesting::ScopedAndroidCoreApiForTesting(
    const AegisAndroidCoreApi* api) {
  base::AutoLock guard(GetApiRegistry().lock);
  previous_ = GetApiRegistry().override_for_testing;
  GetApiRegistry().override_for_testing = api;
}

ScopedAndroidCoreApiForTesting::~ScopedAndroidCoreApiForTesting() {
  base::AutoLock guard(GetApiRegistry().lock);
  GetApiRegistry().override_for_testing = previous_;
}

class AccessAndroidCoreManager::Worker : public net::URLRequest::Delegate {
 public:
  explicit Worker(std::string outbound_json)
      : outbound_json_(std::move(outbound_json)) {}

  ~Worker() override { CleanupCore(); }

  void Prepare(base::OnceCallback<void(AccessAndroidLoopbackReady)> completion) {
    if (prepare_completion_ || verify_completion_) {
      std::move(completion).Run(
          {.error = "Android loopback preparation or probe is in flight."});
      return;
    }
    CleanupCore();
    if (!CanUseAccountAccelerationForCurrentBuild() || outbound_json_.empty()) {
      std::move(completion).Run(
          {.error = "Android account acceleration is unavailable."});
      return;
    }
    const AegisAndroidCoreApi* api = ResolveAndroidCoreApi();
    if (!api) {
      std::move(completion).Run(
          {.error = "libaegis_android_access_core.so is unavailable."});
      return;
    }
    const uint64_t core_id = api->create();
    if (core_id == 0) {
      std::move(completion).Run(
          {.error = "Failed to allocate Android Xray core instance."});
      return;
    }
    if (api->start(core_id, outbound_json_.data(),
                   base::checked_cast<int>(outbound_json_.size())) != 0 ||
        api->is_running(core_id) != 1) {
      api->destroy(core_id);
      std::move(completion).Run(
          {.error = "Failed to start Android Xray outbound runtime."});
      return;
    }

    std::string user = RandomTokenNoColon();
    std::string pass = RandomTokenNoColon();
    if (!aegis_access::IsValidLoopbackBasicCredentials(user, pass)) {
      CleanseAndClear(user);
      CleanseAndClear(pass);
      api->destroy(core_id);
      std::move(completion).Run(
          {.error = "Generated loopback Basic credentials were invalid."});
      return;
    }

    const int bound_port = api->prepare_authenticated_http_loopback(
        core_id, /*requested_port=*/0, user.data(),
        base::checked_cast<int>(user.size()), pass.data(),
        base::checked_cast<int>(pass.size()));
    if (bound_port <= 0 || bound_port > 65535) {
      CleanseAndClear(user);
      CleanseAndClear(pass);
      api->destroy(core_id);
      std::move(completion).Run(
          {.error = "Failed to reserve paused authenticated HTTP loopback."});
      return;
    }

    core_id_ = core_id;
    api_ = api;
    port_ = static_cast<uint16_t>(bound_port);
    registration_id_ = RandomTokenNoColon();
    CleanseAndClearU16(username_);
    CleanseAndClearU16(password_);
    username_ = base::UTF8ToUTF16(user);
    password_ = base::UTF8ToUTF16(pass);
    CleanseAndClear(user);
    CleanseAndClear(pass);
    revoked_ = false;
    activated_ = false;

    ++generation_;
    if (upstream_probe_for_testing_) {
      const bool ok = upstream_probe_for_testing_.Run(*api_, core_id_);
      OnUpstreamCheckFinished(generation_, std::move(completion), ok);
      return;
    }

    prepare_completion_ = std::move(completion);
    timeout_.Start(FROM_HERE, kProbeTimeout,
                   base::BindOnce(&Worker::OnUpstreamCheckTimeout,
                                  weak_factory_.GetWeakPtr(), generation_));
    base::ThreadPool::PostTaskAndReplyWithResult(
        FROM_HERE,
        {base::MayBlock(), base::TaskShutdownBehavior::CONTINUE_ON_SHUTDOWN},
        base::BindOnce(&RunDirectCoreCanarySync, *api_, core_id_,
                       kProbeTimeout),
        base::BindOnce(&Worker::OnAsyncUpstreamCheckFinished,
                       weak_factory_.GetWeakPtr(), generation_));
  }

  void Activate(base::TimeDelta remaining_lease,
                base::OnceCallback<void(bool)> completion) {
    if (core_id_ == 0 || !api_ || revoked_ || activated_ ||
        !remaining_lease.is_positive() || api_->is_running(core_id_) != 1) {
      std::move(completion).Run(false);
      return;
    }
    const int64_t raw_ms = remaining_lease.InMilliseconds();
    const uint32_t clamped_ms = static_cast<uint32_t>(std::clamp<int64_t>(
        raw_ms, 1, std::numeric_limits<uint32_t>::max()));
    if (api_->activate_loopback(core_id_, clamped_ms) != 0) {
      std::move(completion).Run(false);
      return;
    }
    activated_ = true;
    loopback_expiry_boottime_ =
        SystemBootTimeElapsed() + base::Milliseconds(clamped_ms);
    health_.Start(FROM_HERE, base::Seconds(1),
                  base::BindRepeating(&Worker::CheckCoreRunning,
                                      base::Unretained(this)));
    std::move(completion).Run(true);
  }

  void Verify(base::OnceCallback<void(AccessAndroidLoopbackReady)> completion) {
    const auto creds = CurrentCredentials();
    if (core_id_ == 0 || !api_ || revoked_ || !activated_ || port_ == 0 ||
        !creds.has_value() || api_->is_running(core_id_) != 1 ||
        (!loopback_expiry_boottime_.is_zero() &&
         SystemBootTimeElapsed() >= loopback_expiry_boottime_)) {
      std::move(completion).Run(
          {.error = "Android loopback core is not active."});
      return;
    }
    if (prepare_completion_ || verify_completion_) {
      std::move(completion).Run(
          {.error = "Android loopback probe is already running."});
      return;
    }
    if (loopback_probe_for_testing_) {
      const bool ok = loopback_probe_for_testing_.Run(port_, *creds);
      AccessAndroidLoopbackReady res;
      res.ready = ok && api_->is_running(core_id_) == 1 && !revoked_;
      if (res.ready) {
        res.port = port_;
        res.registration_id = registration_id_;
        res.local_credentials = creds;
        res.transport = aegis_access::RegisteredProxyTransport::kHttp;
      } else {
        res.error = "Android loopback 204 probe failed.";
      }
      std::move(completion).Run(std::move(res));
      return;
    }

    verify_completion_ = std::move(completion);
    // Reset the probe URLRequestContext on every Verify() so cached proxy
    // HttpAuthCache entries cannot bypass the 407 -> Basic auth check.
    request_.reset();
    context_.reset();
    {
      net::ProxyConfig proxy;
      proxy.proxy_rules().ParseFromString("http://127.0.0.1:" +
                                          base::NumberToString(port_));
      net::URLRequestContextBuilder builder;
      builder.DisableHttpCache();
      builder.set_proxy_config_service(
          std::make_unique<net::ProxyConfigServiceFixed>(
              net::ProxyConfigWithAnnotation(proxy, kCanaryAnnotation)));
      context_ = builder.Build();
    }
    auth_attempts_ = 0;
    authenticated_ = false;
    timeout_.Start(FROM_HERE, kProbeTimeout,
                   base::BindOnce(&Worker::FinishVerify, base::Unretained(this),
                                  false, "Loopback probe timed out."));
    request_ = context_->CreateRequest(GURL(kCanaryUrl), net::DEFAULT_PRIORITY,
                                       this, kCanaryAnnotation,
                                       net::handles::kInvalidNetworkHandle);
    request_->SetLoadFlags(net::LOAD_DISABLE_CACHE |
                           net::LOAD_DO_NOT_SAVE_COOKIES);
    request_->set_disallow_credentials();
    request_->set_site_for_cookies(net::SiteForCookies());
    request_->Start();
  }

  void RevokeForwarding(base::OnceClosure completion) {
    health_.Stop();
    timeout_.Stop();
    request_.reset();
    context_.reset();
    if (core_id_ != 0 && api_ && !revoked_) {
      api_->revoke_loopback(core_id_);
    }
    revoked_ = true;
    activated_ = false;
    loopback_expiry_boottime_ = base::TimeDelta();
    CleanseAndClearU16(username_);
    CleanseAndClearU16(password_);
    if (prepare_completion_) {
      std::move(prepare_completion_)
          .Run({.error = "Android loopback preparation was revoked."});
    }
    if (verify_completion_) {
      std::move(verify_completion_)
          .Run({.error = "Android loopback probe was revoked."});
    }
    if (completion) {
      std::move(completion).Run();
    }
  }

  void Stop(base::OnceClosure completion) {
    CleanupCore();
    if (completion) {
      std::move(completion).Run();
    }
  }

  void SetStoppedCallback(
      base::RepeatingCallback<void(std::string)> callback) {
    stopped_callback_ = std::move(callback);
  }

  void SetUpstreamProbeForTesting(UpstreamProbeForTesting probe) {
    upstream_probe_for_testing_ = std::move(probe);
  }

  void SetLoopbackProbeForTesting(LoopbackProbeForTesting probe) {
    loopback_probe_for_testing_ = std::move(probe);
  }

 private:
  void OnUpstreamCheckTimeout(uint64_t gen) {
    if (gen != generation_ || !prepare_completion_) {
      return;
    }
    auto cb = std::move(prepare_completion_);
    CleanupCore();
    std::move(cb).Run({.error = "Android upstream 204 check timed out."});
  }

  void OnAsyncUpstreamCheckFinished(uint64_t gen, bool ok) {
    if (gen != generation_ || !prepare_completion_) {
      return;
    }
    timeout_.Stop();
    auto cb = std::move(prepare_completion_);
    OnUpstreamCheckFinished(gen, std::move(cb), ok);
  }

  void OnUpstreamCheckFinished(
      uint64_t gen,
      base::OnceCallback<void(AccessAndroidLoopbackReady)> completion,
      bool ok) {
    if (gen != generation_ || core_id_ == 0 || !api_ || revoked_ || !ok ||
        api_->is_running(core_id_) != 1) {
      CleanupCore();
      std::move(completion).Run(
          {.error = "Android paused upstream 204 check failed."});
      return;
    }
    std::move(completion).Run({
        .ready = true,
        .port = port_,
        .registration_id = registration_id_,
        .local_credentials = CurrentCredentials(),
        .transport = aegis_access::RegisteredProxyTransport::kHttp,
    });
  }

  void CheckCoreRunning() {
    const bool lease_active =
        loopback_expiry_boottime_.is_zero() ||
        SystemBootTimeElapsed() < loopback_expiry_boottime_;
    if (core_id_ != 0 && api_ && !revoked_ && lease_active &&
        api_->is_running(core_id_) == 1) {
      return;
    }
    const std::string reg = registration_id_;
    // Stage 4a: Immediately wipe credentials, drain active tunnels, and stop
    // polling while retaining core_id_ and its bound 127.0.0.1:<port> socket
    // until AccessAccountNodeSource confirms NetworkService removed the
    // loopback config and calls Stop()/destroy() (Stage 4b).
    RevokeForwarding(base::DoNothing());
    if (stopped_callback_ && !reg.empty()) {
      stopped_callback_.Run(reg);
    }
  }

  void CleanupCore() {
    ++generation_;
    health_.Stop();
    timeout_.Stop();
    request_.reset();
    context_.reset();
    if (prepare_completion_) {
      std::move(prepare_completion_)
          .Run({.error = "Android loopback manager stopped."});
    }
    if (verify_completion_) {
      std::move(verify_completion_)
          .Run({.error = "Android loopback manager stopped."});
    }
    if (core_id_ != 0 && api_) {
      if (!revoked_) {
        api_->revoke_loopback(core_id_);
      }
      api_->destroy(core_id_);
    }
    core_id_ = 0;
    api_ = nullptr;
    port_ = 0;
    registration_id_.clear();
    CleanseAndClearU16(username_);
    CleanseAndClearU16(password_);
    loopback_expiry_boottime_ = base::TimeDelta();
    revoked_ = false;
    activated_ = false;
    authenticated_ = false;
    auth_attempts_ = 0;
  }

  // net::URLRequest::Delegate:
  void OnAuthRequired(net::URLRequest* request,
                      const net::AuthChallengeInfo& challenge) override {
    const auto creds = CurrentCredentials();
    if (!creds.has_value() || !challenge.is_proxy ||
        !base::EqualsCaseInsensitiveASCII(challenge.scheme,
                                          net::kBasicAuthScheme) ||
        challenge.realm != "proxy" ||
        challenge.challenger.host() != "127.0.0.1" ||
        challenge.challenger.port() != port_ || ++auth_attempts_ > 1) {
      FinishVerify(false, "Android loopback authentication failed.");
      return;
    }
    authenticated_ = true;
    request->SetAuth(*creds);
  }

  void OnReceivedRedirect(net::URLRequest*,
                          const net::RedirectInfo&,
                          bool* defer_redirect) override {
    *defer_redirect = true;
    FinishVerify(false, "Unexpected redirect on Android loopback probe.");
  }

  void OnSSLCertificateError(net::URLRequest*,
                             int,
                             const net::SSLInfo&,
                             bool) override {
    FinishVerify(false, "Android loopback TLS certificate check failed.");
  }

  void OnResponseStarted(net::URLRequest* request, int error) override {
    const bool ok = error == net::OK && request->GetResponseCode() == 204 &&
                    authenticated_;
    FinishVerify(ok, "Android loopback HTTPS 204 check failed.");
  }

  void OnReadCompleted(net::URLRequest*, int) override {}

  void FinishVerify(bool ok, std::string error) {
    timeout_.Stop();
    request_.reset();
    const bool healthy =
        ok && core_id_ != 0 && api_ && !revoked_ && activated_ &&
        api_->is_running(core_id_) == 1;
    AccessAndroidLoopbackReady result;
    result.ready = healthy;
    if (healthy) {
      result.port = port_;
      result.registration_id = registration_id_;
      result.local_credentials = CurrentCredentials();
      result.transport = aegis_access::RegisteredProxyTransport::kHttp;
    } else {
      result.error = std::move(error);
    }
    if (verify_completion_) {
      std::move(verify_completion_).Run(std::move(result));
    }
  }

  std::optional<net::AuthCredentials> CurrentCredentials() const {
    if (username_.empty() || password_.empty()) {
      return std::nullopt;
    }
    return net::AuthCredentials(username_, password_);
  }

  const std::string outbound_json_;
  raw_ptr<const AegisAndroidCoreApi> api_ = nullptr;
  uint64_t core_id_ = 0;
  uint64_t generation_ = 0;
  uint16_t port_ = 0;
  std::string registration_id_;
  std::u16string username_;
  std::u16string password_;
  base::TimeDelta loopback_expiry_boottime_;
  bool revoked_ = false;
  bool activated_ = false;
  bool authenticated_ = false;
  int auth_attempts_ = 0;
  base::OneShotTimer timeout_;
  base::RepeatingTimer health_;
  std::unique_ptr<net::URLRequestContext> context_;
  std::unique_ptr<net::URLRequest> request_;
  base::OnceCallback<void(AccessAndroidLoopbackReady)> prepare_completion_;
  base::OnceCallback<void(AccessAndroidLoopbackReady)> verify_completion_;
  base::RepeatingCallback<void(std::string)> stopped_callback_;
  UpstreamProbeForTesting upstream_probe_for_testing_;
  LoopbackProbeForTesting loopback_probe_for_testing_;
  base::WeakPtrFactory<Worker> weak_factory_{this};
};

AccessAndroidCoreManager::AccessAndroidCoreManager(
    std::string subscription_outbound_json) {
  base::Thread::Options options;
  options.message_pump_type = base::MessagePumpType::IO;
  thread_ = std::make_unique<base::Thread>("AccessAndroidCore");
  CHECK(thread_->StartWithOptions(std::move(options)));
  worker_ = base::SequenceBound<Worker>(
      thread_->task_runner(), std::move(subscription_outbound_json));
}

AccessAndroidCoreManager::~AccessAndroidCoreManager() {
  worker_.Reset();
  thread_->DetachFromSequence();
  base::ThreadPool::PostTask(
      FROM_HERE,
      {base::MayBlock(), base::WithBaseSyncPrimitives(),
       base::TaskShutdownBehavior::BLOCK_SHUTDOWN},
      base::BindOnce([](std::unique_ptr<base::Thread> thread) { thread->Stop(); },
                     std::move(thread_)));
}

void AccessAndroidCoreManager::Prepare(
    base::OnceCallback<void(AccessAndroidLoopbackReady)> completion) {
  worker_.AsyncCall(&Worker::Prepare)
      .WithArgs(base::BindPostTaskToCurrentDefault(std::move(completion)));
}

void AccessAndroidCoreManager::Activate(
    base::TimeDelta remaining_lease,
    base::OnceCallback<void(bool)> completion) {
  worker_.AsyncCall(&Worker::Activate)
      .WithArgs(remaining_lease,
                base::BindPostTaskToCurrentDefault(std::move(completion)));
}

void AccessAndroidCoreManager::Verify(
    base::OnceCallback<void(AccessAndroidLoopbackReady)> completion) {
  worker_.AsyncCall(&Worker::Verify)
      .WithArgs(base::BindPostTaskToCurrentDefault(std::move(completion)));
}

void AccessAndroidCoreManager::RevokeForwarding(base::OnceClosure completion) {
  worker_.AsyncCall(&Worker::RevokeForwarding)
      .WithArgs(base::BindPostTaskToCurrentDefault(std::move(completion)));
}

void AccessAndroidCoreManager::Stop(base::OnceClosure completion) {
  worker_.AsyncCall(&Worker::Stop)
      .WithArgs(base::BindPostTaskToCurrentDefault(std::move(completion)));
}

void AccessAndroidCoreManager::SetStoppedCallback(
    base::RepeatingCallback<void(std::string)> callback) {
  worker_.AsyncCall(&Worker::SetStoppedCallback)
      .WithArgs(base::BindPostTaskToCurrentDefault(std::move(callback)));
}

void AccessAndroidCoreManager::SetUpstreamProbeForTesting(
    UpstreamProbeForTesting probe) {
  worker_.AsyncCall(&Worker::SetUpstreamProbeForTesting)
      .WithArgs(std::move(probe));
}

void AccessAndroidCoreManager::SetLoopbackProbeForTesting(
    LoopbackProbeForTesting probe) {
  worker_.AsyncCall(&Worker::SetLoopbackProbeForTesting)
      .WithArgs(std::move(probe));
}

}  // namespace aegis::access
