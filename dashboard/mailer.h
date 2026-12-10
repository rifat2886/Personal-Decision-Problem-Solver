// mailer.h — Gmail SMTP mail for the C++ dashboard server.
//
// Gmail auth batch (2026-12-06, Tarunno-style): registration email
// verification, forgot-password reset links, task-complete and welcome
// mails. Header-only on purpose (same pattern as pg_store.h), so no
// build command, Makefile target, CI step, Dockerfile or .bat
// launcher needs a new source file.
//
// Configuration (environment only, never in code, logs, or replies):
//   SMTP_HOST   e.g. smtp.gmail.com (unset = log mode, see below)
//   SMTP_PORT   default 587 (STARTTLS)
//   SMTP_USER   Gmail address (also the login for AUTH LOGIN)
//   SMTP_PASS   Gmail app password (NOT the account password)
//   SMTP_FROM   From address shown on the mail (default SMTP_USER)
//   APP_URL     public base URL used inside mail links, e.g.
//               https://personal-decision-problem-solver.rsfollow.me (default http://localhost:8000)
//
// Log mode: when SMTP is not configured (or libcurl was not compiled
// in), sendMail() does NOT touch the network. It appends one JSON
// line per mail to <dataDir>/mail_log.txt and writes one short line
// to stderr. The local test suites run in log mode with no real
// credentials and read mail_log.txt to find the verification and
// reset links. Log mode therefore keeps every mail flow testable
// without a Gmail account, exactly like Tarunno's MAIL_MAILER=log.
//
// Security rules (do not weaken them):
// - Credentials come only from the environment, read fresh on every
//   call. They are never written to a file, never stored in a
//   struct that is logged, and never included in any error string,
//   log line, or HTTP response.
// - The SMTP password is sent only to the configured SMTP host, in
//   the libcurl AUTH LOGIN exchange over a STARTTLS session
//   (CURLOPT_USE_SSL = CURLUSESSL_ALL refuses a plaintext login).
// - Mail bodies contain verification/reset links with unguessable
//   tokens. The full body is written ONLY to mail_log.txt in the
//   server's private data directory (same trust level as users.txt,
//   never served as a static file). Stderr gets only the recipient
//   and subject, never the body or a token.
// - Header injection: CR/LF are stripped from the recipient and
//   subject before the message is built; the body goes after the
//   blank line that ends the headers.

#ifndef PDPS_MAILER_H
#define PDPS_MAILER_H

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <string>

#if !defined(PDPS_NO_CURL) && defined(__has_include)
#if __has_include(<curl/curl.h>)
#define PDPS_MAILER_HAS_CURL 1
#include <curl/curl.h>
#include <mutex>
#endif
#endif

namespace mailer {

struct Config {
    std::string host;
    int port = 587;
    std::string user;
    std::string pass;
    std::string from;
    std::string appUrl;
};

// Read the mail configuration from the environment. No value is
// ever logged by this function or its callers.
inline Config configFromEnv() {
    Config c;
    auto envOr = [](const char* name, const char* fallback) {
        const char* v = std::getenv(name);
        return (v != nullptr && v[0] != '\0') ? std::string(v) : std::string(fallback);
    };
    c.host = envOr("SMTP_HOST", "");
    c.port = std::atoi(envOr("SMTP_PORT", "587").c_str());
    if (c.port <= 0 || c.port > 65535) c.port = 587;
    c.user = envOr("SMTP_USER", "");
    c.pass = envOr("SMTP_PASS", "");
    c.from = envOr("SMTP_FROM", c.user.c_str());
    c.appUrl = envOr("APP_URL", "http://localhost:8000");
    while (!c.appUrl.empty() && c.appUrl.back() == '/') c.appUrl.pop_back();
    return c;
}

inline std::string appUrl() { return configFromEnv().appUrl; }

// True only when a real SMTP send is possible.
inline bool smtpConfigured(const Config& c) {
    return !c.host.empty() && !c.user.empty() && !c.pass.empty() && !c.from.empty();
}

namespace detail {

// Percent-encode one query value (RFC 3986 unreserved set kept).
inline std::string urlEncode(const std::string& s) {
    static const char* hex = "0123456789ABCDEF";
    std::string out;
    for (unsigned char ch : s) {
        if ((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
            (ch >= '0' && ch <= '9') || ch == '-' || ch == '_' ||
            ch == '.' || ch == '~')
            out += (char)ch;
        else {
            out += '%';
            out += hex[(ch >> 4) & 0xF];
            out += hex[ch & 0xF];
        }
    }
    return out;
}

// Strip CR/LF so a caller-supplied value can never smuggle a new
// header line into the message (subject and recipient only; the
// body goes after the header blank line and is safe as-is).
inline std::string stripCrlf(const std::string& s) {
    std::string out;
    for (char ch : s) if (ch != '\r' && ch != '\n') out += ch;
    return out;
}

// Minimal JSON string escape for the one-line log file.
inline std::string jsonEscapeLog(const std::string& s) {
    std::string out;
    for (unsigned char ch : s) {
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) { char buf[8]; std::snprintf(buf, sizeof(buf), "\\u%04x", ch); out += buf; }
                else out += (char)ch;
        }
    }
    return out;
}

// Local timestamp "YYYY-MM-DD HH:MM:SS" for the log file.
inline std::string logStamp() {
    std::time_t t = std::time(nullptr);
    struct tm tmv;
#ifdef _WIN32
    localtime_s(&tmv, &t);
#else
    localtime_r(&t, &tmv);
#endif
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%04d-%02d-%02d %02d:%02d:%02d",
                  tmv.tm_year + 1900, tmv.tm_mon + 1, tmv.tm_mday,
                  tmv.tm_hour, tmv.tm_min, tmv.tm_sec);
    return buf;
}

#ifdef PDPS_MAILER_HAS_CURL
struct UploadCtx {
    const char* data = nullptr;
    std::size_t len = 0;
    std::size_t pos = 0;
};

inline std::size_t uploadRead(char* ptr, std::size_t size, std::size_t nmemb, void* userdata) {
    UploadCtx* ctx = static_cast<UploadCtx*>(userdata);
    std::size_t room = size * nmemb;
    std::size_t left = ctx->len - ctx->pos;
    std::size_t n = left < room ? left : room;
    if (n > 0) {
        std::memcpy(ptr, ctx->data + ctx->pos, n);
        ctx->pos += n;
    }
    return n;
}

// Real SMTP send. Returns true only on a 2xx SMTP answer. The
// password travels only inside libcurl's AUTH exchange.
inline bool smtpSend(const Config& c, const std::string& to,
                     const std::string& subject, const std::string& body) {
    static std::once_flag flag;
    std::call_once(flag, []() { curl_global_init(CURL_GLOBAL_DEFAULT); });
    std::string msg = "From: " + stripCrlf(c.from) + "\r\n"
                      "To: " + stripCrlf(to) + "\r\n"
                      "Subject: " + stripCrlf(subject) + "\r\n"
                      "Content-Type: text/plain; charset=UTF-8\r\n"
                      "\r\n" + body + "\r\n";
    CURL* curl = curl_easy_init();
    if (!curl) return false;
    struct curl_slist* rcpt = nullptr;
    rcpt = curl_slist_append(rcpt, stripCrlf(to).c_str());
    UploadCtx ctx{msg.data(), msg.size(), 0};
    std::string url = "smtp://" + c.host + ":" + std::to_string(c.port);
    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_USE_SSL, (long)CURLUSESSL_ALL);
    curl_easy_setopt(curl, CURLOPT_USERNAME, c.user.c_str());
    curl_easy_setopt(curl, CURLOPT_PASSWORD, c.pass.c_str());
    curl_easy_setopt(curl, CURLOPT_MAIL_FROM, ("<" + stripCrlf(c.from) + ">").c_str());
    curl_easy_setopt(curl, CURLOPT_MAIL_RCPT, rcpt);
    curl_easy_setopt(curl, CURLOPT_UPLOAD, 1L);
    curl_easy_setopt(curl, CURLOPT_READFUNCTION, uploadRead);
    curl_easy_setopt(curl, CURLOPT_READDATA, &ctx);
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 10L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, 15L);
    CURLcode rc = curl_easy_perform(curl);
    curl_slist_free_all(rcpt);
    curl_easy_cleanup(curl);
    if (rc != CURLE_OK) {
        std::fprintf(stderr, "[mail:smtp] send failed to=%s rc=%d\n",
                     stripCrlf(to).c_str(), (int)rc);
        return false;
    }
    return true;
}
#endif  // PDPS_MAILER_HAS_CURL

}  // namespace detail

// Links the dashboard understands on page load (see app.js):
//   /?verify=<token>&user=<username>  -> POST /api/auth/verify-email
//   /?reset=<token>&email=<email>     -> reset-password form
inline std::string verificationLink(const std::string& username, const std::string& token) {
    return appUrl() + "/?verify=" + detail::urlEncode(token) +
           "&user=" + detail::urlEncode(username);
}

inline std::string resetLink(const std::string& email, const std::string& token) {
    return appUrl() + "/?reset=" + detail::urlEncode(token) +
           "&email=" + detail::urlEncode(email);
}

// Send one plain-text mail. In log mode (SMTP not configured, or
// libcurl not compiled in) the mail is appended to
// <dataDir>/mail_log.txt as one JSON line and a short line goes to
// stderr; the call still returns true, so registration and
// forgot-password flows keep working in tests and on machines
// without mail credentials. In SMTP mode returns false only when
// the send itself fails; callers must never fail a user-visible
// action on a mail failure alone (registration already created
// the account; the user can ask for a resend).
inline bool sendMail(const std::string& to, const std::string& subject,
                     const std::string& body, const std::string& dataDir) {
    Config cfg = configFromEnv();
#ifdef PDPS_MAILER_HAS_CURL
    if (smtpConfigured(cfg)) return detail::smtpSend(cfg, to, subject, body);
#else
    (void)cfg;
#endif
    // Log mode.
    std::string path = dataDir.empty() ? "mail_log.txt" : dataDir + "/mail_log.txt";
    std::ofstream out(path, std::ios::app);
    if (out) {
        out << "{\"to\":\"" << detail::jsonEscapeLog(to)
            << "\",\"subject\":\"" << detail::jsonEscapeLog(subject)
            << "\",\"body\":\"" << detail::jsonEscapeLog(body)
            << "\",\"time\":\"" << detail::logStamp() << "\"}\n";
    }
    std::fprintf(stderr, "[mail:log] to=%s subject=%s\n",
                 detail::stripCrlf(to).c_str(), detail::stripCrlf(subject).c_str());
    return true;
}

}  // namespace mailer

#endif  // PDPS_MAILER_H
