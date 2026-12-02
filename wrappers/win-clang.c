#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

static wchar_t cfg[32768];
static char line[32768];
static wchar_t real[32768];

int main(void) {
    DWORD len = GetModuleFileNameW(NULL, cfg, 32760);
    if (!len || len >= 32760) return 1;

    wchar_t *dot = wcsrchr(cfg, L'.');
    wchar_t *sep1 = wcsrchr(cfg, L'\\');
    wchar_t *sep2 = wcsrchr(cfg, L'/');
    wchar_t *sep = (sep1 && sep2) ? (sep1 > sep2 ? sep1 : sep2) : (sep1 ? sep1 : sep2);
    if (dot && (!sep || dot > sep)) {
        wcscpy(dot, L".cfg");
    } else {
        wcscat(cfg, L".cfg");
    }

    FILE *f = _wfopen(cfg, L"rb");
    if (!f) {
        fwprintf(stderr, L"win-clang: failed to open config file: %ls\n", cfg);
        return 1;
    }
    if (!fgets(line, sizeof(line), f)) {
        fclose(f);
        fwprintf(stderr, L"win-clang: empty config file: %ls\n", cfg);
        return 1;
    }
    fclose(f);

    char *s = line;
    if (*s != '#') return 1;
    s++;
    while (*s == ' ' || *s == '\t') s++;
    size_t slen = strlen(s);
    while (slen && (s[slen - 1] == '\n' || s[slen - 1] == '\r')) s[--slen] = '\0';
    if (!slen) return 1;

    if (!MultiByteToWideChar(CP_UTF8, 0, s, -1, real, 32768)) return 1;

    const wchar_t *tail = GetCommandLineW();
    while (*tail == L' ' || *tail == L'\t') tail++;
    if (*tail == L'"') {
        tail++;
        while (*tail && *tail != L'"') tail++;
        if (*tail == L'"') tail++;
    } else {
        while (*tail && *tail != L' ' && *tail != L'\t') tail++;
    }

    size_t need = wcslen(real) + wcslen(cfg) + wcslen(tail) + 17;
    wchar_t *cmd = (wchar_t *)malloc(need * sizeof(wchar_t));
    if (!cmd) return 1;
    wcscpy(cmd, L"\"");
    wcscat(cmd, real);
    wcscat(cmd, L"\" --config \"");
    wcscat(cmd, cfg);
    wcscat(cmd, L"\" ");
    wcscat(cmd, tail);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    if (!CreateProcessW(real, cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) {
        fwprintf(stderr, L"win-clang: CreateProcessW failed (%lu) for %ls\n", GetLastError(), real);
        free(cmd);
        return 1;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    free(cmd);
    return (int)code;
}
