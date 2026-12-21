(async () => {
  const outputId = "studio-compact-reader-result";
  const photoId = "__PHOTO_ID__";
  const mode = "__MODE__";
  const MAX_SCRIPTS = 500;
  const MAX_NODES = 250000;
  const MAX_MEDIA_NODES = 5000;
  const MAX_ATTACHMENT_DEPTH = 32;
  const MAX_POLL_ITERATIONS = 100;
  const POLL_INTERVAL_MS = 300;
  const MAX_WAIT_MS = 25000;

  const forbidden = new Set([
    "attached_story", "comments", "comment_rendering_instance",
    "comment_rendering_instance_for_feed_location", "comment_list_renderer",
    "display_comments", "interesting_top_level_comments", "recommended_stories", "related_stories"
  ]);
  const pick = (value, keys) => {
    const result = {};
    if (value && typeof value === "object") {
      for (const key of keys) if (Object.hasOwn(value, key)) result[key] = value[key];
    }
    return result;
  };
  const mediaSummary = (media) => {
    const result = pick(media, ["id", "__typename"]);
    if (String(media?.id) !== photoId) return result;
    const images = [];
    const pending = [media];
    const visited = new Set();
    let steps = 0;
    while (pending.length && steps < MAX_MEDIA_NODES) {
      const node = pending.pop();
      steps += 1;
      if (!node || typeof node !== "object") continue;
      if (visited.has(node)) continue;
      visited.add(node);
      const uri = node.uri || node.url;
      if (typeof uri === "string") {
        try {
          const url = new URL(uri);
          if (url.protocol === "https:" && (url.hostname === "fbcdn.net" || url.hostname.endsWith(".fbcdn.net"))) {
            images.push(pick({uri, width: node.width, height: node.height}, ["uri", "width", "height"]));
          }
        } catch {}
      }
      pending.push(...Object.values(node));
    }
    if (images.length) result.images = images;
    return result;
  };
  const attachmentSummary = (att, depth = 0) => {
    const result = {};
    if (!att || typeof att !== "object" || depth >= MAX_ATTACHMENT_DEPTH) return result;
    for (const key of ["media", "target"]) {
      if (att?.[key] && typeof att[key] === "object") result[key] = mediaSummary(att[key]);
    }
    if (att?.styles?.attachment) result.styles = {attachment: attachmentSummary(att.styles.attachment, depth + 1)};
    for (const key of ["all_subattachments", "subattachments"]) {
      if (Array.isArray(att?.[key]?.nodes)) {
        result[key] = {nodes: att[key].nodes.map(node => attachmentSummary(node, depth + 1))};
      }
    }
    return result;
  };
  const commentSummary = (node) => {
    const result = {};
    for (const key of ["comment_rendering_instance", "comment_rendering_instance_for_feed_location"]) {
      if (node?.[key]?.comments) result[key] = {comments: pick(node[key].comments, ["total_count"])};
    }
    return result;
  };
  const feedbackSummary = (node) => {
    const summary = node?.comet_ufi_summary_and_actions_renderer;
    const feedback = summary?.feedback;
    if (!feedback) return null;
    const minimal = {
      reaction_count: pick(feedback.reaction_count, ["count"]),
      ...commentSummary(feedback)
    };
    if (Array.isArray(feedback.top_reactions?.edges)) {
      minimal.top_reactions = {
        edges: feedback.top_reactions.edges.map(edge => ({
          ...pick(edge, ["reaction_count"]),
          node: pick(edge?.node, ["id", "reaction_type", "localized_name", "name"])
        }))
      };
    }
    return {
      ...commentSummary(node),
      comet_ufi_summary_and_actions_renderer: {
        ...commentSummary(summary),
        feedback: minimal
      }
    };
  };
  const payloads = () => Array.from(document.querySelectorAll('script[type="application/json"][data-sjs]'))
    .slice(0, MAX_SCRIPTS)
    .flatMap(script => {
      try { return [JSON.parse(script.textContent)]; } catch { return []; }
    });
  function extractPost() {
    const canonical = document.querySelector('link[rel~="canonical"]')?.href;
    const ogURL = document.querySelector('meta[property="og:url"]')?.content;
    const id = (canonical || ogURL || "").match(/\/posts\/(?:[^/]+\/)?(\d+)\/?(?:\?.*)?$/)?.[1];
    if (!id) return null;
    const story = [];
    const pending = payloads().map(node => [node, false]);
    const visited = new Set();
    let steps = 0;
    let hasPhoto = false;
    let hasFeedback = false;
    while (pending.length && steps < MAX_NODES) {
      const [node, previous] = pending.pop();
      steps += 1;
      if (!node || typeof node !== "object") continue;
      if (Array.isArray(node)) {
        if (visited.has(node)) continue;
        visited.add(node);
        for (const value of node) pending.push([value, previous]);
        continue;
      }
      if (visited.has(node)) continue;
      visited.add(node);
      if (node.__typename === "Comment") continue;
      let target = previous;
      if (node.post_id !== null && node.post_id !== undefined) {
        if (String(node.post_id) !== id) continue;
        target = true;
      }
      if (target) {
        const info = pick(node, ["post_id", "__typename", "url", "permalink_url", "wwwURL"]);
        if (Array.isArray(node.actors)) info.actors = node.actors.map(actor => pick(actor, ["id", "url", "uri"]));
        if (Array.isArray(node.attachments)) {
          info.attachments = node.attachments.map(att => attachmentSummary(att, 0));
          const check = [...info.attachments];
          let checkSteps = 0;
          while (check.length && checkSteps < MAX_MEDIA_NODES) {
            const attachment = check.pop();
            checkSteps += 1;
            if (String(attachment?.media?.id) === photoId || String(attachment?.target?.id) === photoId) hasPhoto = true;
            if (attachment?.styles?.attachment) check.push(attachment.styles.attachment);
            for (const key of ["all_subattachments", "subattachments"]) {
              if (Array.isArray(attachment?.[key]?.nodes)) check.push(...attachment[key].nodes);
            }
          }
        }
        const feedback = feedbackSummary(node.feedback_target_with_context);
        if (feedback) {
          info.feedback_target_with_context = feedback;
          hasFeedback = true;
        }
        if (info.post_id !== undefined || info.actors || info.attachments || feedback || info.url || info.permalink_url || info.wwwURL) {
          story.push(info);
        }
      }
      for (const [key, value] of Object.entries(node)) {
        if (!forbidden.has(key)) pending.push([value, target]);
      }
    }
    if (!hasPhoto || !hasFeedback) return null;
    return {
      title: document.title,
      canonical,
      og_url: ogURL,
      og_image: document.querySelector('meta[property="og:image"]')?.content || null,
      payload: {post_id: id, story}
    };
  }
  function extractGrid() {
    const grids = [];
    const pending = payloads();
    const visited = new Set();
    let steps = 0;
    while (pending.length && steps < MAX_NODES) {
      const node = pending.pop();
      steps += 1;
      if (!node || typeof node !== "object") continue;
      if (visited.has(node)) continue;
      visited.add(node);
      if (node.__typename === "TimelineAppCollectionPhotosRenderer" && Array.isArray(node.collection?.pageItems?.edges)) {
        const edges = [];
        for (const edge of node.collection.pageItems.edges) {
          const photo = edge?.node?.node;
          if (photo?.__typename !== "Photo" || !photo.viewer_image) continue;
          edges.push({node: {node: {
            ...pick(photo, ["__typename", "id", "accessibility_caption"]),
            viewer_image: pick(photo.viewer_image, ["uri", "width", "height"])
          }}});
        }
        if (edges.length) grids.push({__typename: node.__typename, collection: {pageItems: {edges}}});
      } else {
        pending.push(...Object.values(node));
      }
    }
    return grids.length ? {payload: grids} : null;
  }
  const deadline = Date.now() + MAX_WAIT_MS;
  let result = null;
  let pollCount = 0;
  while (!result && Date.now() < deadline && pollCount < MAX_POLL_ITERATIONS) {
    pollCount += 1;
    result = mode === "grid" ? extractGrid() : extractPost();
    if (!result && Date.now() < deadline && pollCount < MAX_POLL_ITERATIONS) {
      await new Promise(resolve => setTimeout(resolve, POLL_INTERVAL_MS));
    }
  }
  for (const existing of document.querySelectorAll(`#${outputId}`)) {
    existing.remove();
  }
  const output = document.createElement("pre");
  output.id = outputId;
  output.textContent = JSON.stringify(result || {error: "Expected public Facebook payload not available"});
  const host = document.body || document.documentElement;
  if (host) host.appendChild(output);
})();
