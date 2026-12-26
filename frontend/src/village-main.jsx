import React from "react";
import ReactDOM from "react-dom/client";
import VillagePage from "./VillagePage.jsx";

// Deliberately its own React root, separate from main.jsx/App.jsx --
// this page shares no layout, header, or navigation with the Clipper
// console. Visiting /village.html gets you ONLY the village, nothing else.
ReactDOM.createRoot(document.getElementById("village-root")).render(
  <React.StrictMode>
    <VillagePage />
  </React.StrictMode>
);