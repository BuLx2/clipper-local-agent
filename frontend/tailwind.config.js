/**
 * Design tokens for the "operator console" direction:
 * a near-black recording-booth background, an amber "tally light"
 * accent (the color of an on-air/recording indicator), and a teal
 * used sparingly for success/DONE states. Monospace for anything
 * that's data (logs, timestamps, scores) -- sans for UI chrome.
 */
export default {
  content: ["./index.html", "./src/**/*.{js,jsx}"],
  theme: {
    extend: {
      colors: {
        console: {
          bg: "#0B0F14",
          panel: "#11161D",
          border: "#1E2630",
          text: "#D7DEE6",
          dim: "#6B7684",
        },
        tally: {
          DEFAULT: "#F5A623",
          dim: "#7A5417",
        },
        signal: {
          done: "#2DD4BF",
          error: "#F0554A",
        },
      },
      fontFamily: {
        mono: ["JetBrains Mono", "ui-monospace", "SFMono-Regular", "monospace"],
        sans: ["Inter", "ui-sans-serif", "system-ui", "sans-serif"],
      },
    },
  },
  plugins: [],
};
