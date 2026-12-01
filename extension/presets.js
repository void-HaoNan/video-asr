const VideoPresets = {
  asr: {title: "字幕转写", options: {asr_enabled: true, ocr_enabled: false, vision_enabled: false, diarization_enabled: false}},
  asr_ocr: {title: "字幕图文", options: {asr_enabled: true, ocr_enabled: true, vision_enabled: false, diarization_enabled: false}},
  ocr_vision: {title: "画面理解", options: {asr_enabled: false, ocr_enabled: true, vision_enabled: true, diarization_enabled: false}},
  interview: {title: "访谈对话", options: {asr_enabled: true, ocr_enabled: true, vision_enabled: false, diarization_enabled: true}},
  full: {title: "全量分析", options: {asr_enabled: true, ocr_enabled: true, vision_enabled: true, diarization_enabled: true}},
  custom: {title: "自定义", options: {asr_enabled: true, ocr_enabled: false, vision_enabled: false, diarization_enabled: false}},
};
if (typeof module !== "undefined") module.exports = VideoPresets;
