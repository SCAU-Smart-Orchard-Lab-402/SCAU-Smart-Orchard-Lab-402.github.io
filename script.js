const header = document.querySelector("[data-header]");
const menuButton = document.querySelector("[data-menu-button]");
const navigation = document.querySelector("[data-nav]");
const navigationLinks = [...document.querySelectorAll(".site-nav a[href^='#']")];
const sections = [...document.querySelectorAll("main section[id]")];
const demoVideo = document.querySelector("[data-demo-video]");
const videoToggle = document.querySelector("[data-video-toggle]");
const stageSection = document.querySelector("[data-stage]");
const statement = document.querySelector("[data-statement]");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

const clamp = (value, min = 0, max = 1) => Math.min(max, Math.max(min, value));

const closeMenu = () => {
  if (!menuButton || !navigation) return;
  menuButton.setAttribute("aria-expanded", "false");
  navigation.classList.remove("open");
  document.body.classList.remove("menu-open");
};

menuButton?.addEventListener("click", () => {
  const willOpen = menuButton.getAttribute("aria-expanded") !== "true";
  menuButton.setAttribute("aria-expanded", String(willOpen));
  navigation?.classList.toggle("open", willOpen);
  document.body.classList.toggle("menu-open", willOpen);
});

navigationLinks.forEach((link) => link.addEventListener("click", closeMenu));

window.addEventListener("resize", () => {
  if (window.innerWidth > 840) closeMenu();
});

const revealObserver = new IntersectionObserver(
  (entries) => {
    entries.forEach((entry) => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add("visible");
      revealObserver.unobserve(entry.target);
    });
  },
  { threshold: 0.12, rootMargin: "0px 0px -40px" },
);

document.querySelectorAll(".reveal").forEach((element, index) => {
  element.style.transitionDelay = `${(index % 3) * 90}ms`;
  revealObserver.observe(element);
});

const navObserver = new IntersectionObserver(
  (entries) => {
    const visibleEntry = entries
      .filter((entry) => entry.isIntersecting)
      .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
    if (!visibleEntry) return;
    navigationLinks.forEach((link) => {
      link.classList.toggle("active", link.getAttribute("href").slice(1) === visibleEntry.target.id);
    });
  },
  { threshold: [0.15, 0.35, 0.6], rootMargin: "-20% 0px -58% 0px" },
);

sections.forEach((section) => navObserver.observe(section));

const characters = [];
if (statement) {
  const text = statement.textContent.trim().replace(/\s+/g, " ");
  statement.setAttribute("aria-label", text);
  statement.textContent = "";
  for (const character of text) {
    const span = document.createElement("span");
    span.className = "char";
    span.setAttribute("aria-hidden", "true");
    span.textContent = character;
    statement.append(span);
    characters.push(span);
  }
}

let litCount = -1;
let frameRequested = false;

const updateScrollEffects = () => {
  frameRequested = false;
  const viewport = window.innerHeight;
  header?.classList.toggle("scrolled", window.scrollY > 24);

  if (stageSection) {
    const top = stageSection.getBoundingClientRect().top;
    const progress = reducedMotion.matches ? 1 : clamp((viewport - top) / (viewport * 0.8));
    stageSection.style.setProperty("--p", progress.toFixed(3));
  }

  if (characters.length) {
    const rect = statement.getBoundingClientRect();
    const start = viewport * 0.85;
    const end = viewport * 0.35;
    const progress = reducedMotion.matches ? 1 : clamp((start - rect.top) / (start - end + rect.height));
    const count = Math.round(progress * characters.length);
    if (count !== litCount) {
      characters.forEach((span, index) => span.classList.toggle("lit", index < count));
      litCount = count;
    }
  }
};

const requestScrollEffects = () => {
  if (frameRequested) return;
  frameRequested = true;
  requestAnimationFrame(updateScrollEffects);
};

window.addEventListener("scroll", requestScrollEffects, { passive: true });
window.addEventListener("resize", requestScrollEffects);
updateScrollEffects();

document.querySelectorAll("[data-spotlight]").forEach((element) => {
  element.addEventListener("pointermove", (event) => {
    const rect = element.getBoundingClientRect();
    element.style.setProperty("--mx", `${event.clientX - rect.left}px`);
    element.style.setProperty("--my", `${event.clientY - rect.top}px`);
  });
});

if (demoVideo && videoToggle) {
  // The file is already transcoded to 1.5×, so playback stays at 1.0.
  demoVideo.playbackRate = 1;
  let pausedByUser = reducedMotion.matches;

  const syncToggle = () => {
    const paused = demoVideo.paused;
    videoToggle.classList.toggle("is-paused", paused);
    videoToggle.setAttribute("aria-label", paused ? "播放视频" : "暂停视频");
  };

  if (pausedByUser) demoVideo.pause();
  demoVideo.addEventListener("play", syncToggle);
  demoVideo.addEventListener("pause", syncToggle);
  videoToggle.addEventListener("click", () => {
    pausedByUser = !demoVideo.paused;
    if (demoVideo.paused) demoVideo.play().catch(() => {});
    else demoVideo.pause();
  });

  new IntersectionObserver(([entry]) => {
    if (!entry.isIntersecting) demoVideo.pause();
    else if (!pausedByUser) demoVideo.play().catch(() => {});
  }, { threshold: 0.2 }).observe(demoVideo);
  syncToggle();
}

document.querySelectorAll("[data-year]").forEach((element) => {
  element.textContent = String(new Date().getFullYear());
});
