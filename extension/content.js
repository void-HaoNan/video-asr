chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type !== "GET_VIDEO_INFO") return false;
  sendResponse({
    url: VideoSites.canonicalize(location.href),
    title: document.title,
    platform: location.hostname,
  });
  return false;
});
