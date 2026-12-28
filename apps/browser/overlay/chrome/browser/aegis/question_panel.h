// Copyright 2026 GCSA
#ifndef CHROME_BROWSER_AEGIS_QUESTION_PANEL_H_
#define CHROME_BROWSER_AEGIS_QUESTION_PANEL_H_

#include "base/command_line.h"
#include "build/build_config.h"
#include "chrome/browser/ui/side_panel/side_panel_entry_id.h"
#include "chrome/common/aegis/features.h"

namespace aegis {

// 正式 Windows 助手由独立组件提供。普通问答与翻译共用受限侧栏，
// 高级操作、选区和原有会话仍由原生助手接收。
inline bool UseQuestionPanel() {
#if BUILDFLAG(IS_WIN)
  return !features::BundledAssistantRoot().empty();
#else
  return false;
#endif
}

// 显式启动独立助手时，原生助手无法接收阅读 WebUI 的文档请求。
// 只改变网页操作的接收方，工具栏与高级助手仍沿用原本的入口。
inline bool UsePageQuestionPanel() {
  return UseQuestionPanel() || base::CommandLine::ForCurrentProcess()->HasSwitch(
                                   features::kAssistantRuntimeSwitch);
}

inline SidePanelEntryId AssistantEntry() {
  return UseQuestionPanel() ? SidePanelEntryId::kAegisReading
                            : SidePanelEntryId::kAegisAgent;
}

}  // namespace aegis
#endif  // CHROME_BROWSER_AEGIS_QUESTION_PANEL_H_
