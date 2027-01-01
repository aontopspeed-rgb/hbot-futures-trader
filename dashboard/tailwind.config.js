/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        terminal: {
          bg: "#070b14",
          card: "#0f172a",
          border: "#1e293b",
          accent: "#38bdf8",
        },
      },
    },
  },
  plugins: [],
};
