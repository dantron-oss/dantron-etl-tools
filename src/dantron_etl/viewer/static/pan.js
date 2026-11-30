// Drag to move around, the way a map moves: the pipeline's canvas, its data pane, and a chain's graph.
//
// A press that moves only a few pixels is still a click, so a step opens as before. Once the press
// has moved further, the drawing follows the pointer, and letting go is not a click: nothing under
// the pointer opens. The scrollbars, the arrow keys and the zoom controls work as before.
(() => {
  const STILL = 4; // pixels a press may wander and still be a click

  for (const area of document.querySelectorAll('.flowpane .canvas, .datapane, .chain .graph')) {
    let dragged = false;

    area.addEventListener('pointerdown', down => {
      if (down.button !== 0 || down.pointerType === 'touch') return; // a finger already scrolls
      if (down.target.closest('button, input, select, textarea, label')) return;
      const x = down.clientX, y = down.clientY;
      const left = area.scrollLeft, top = area.scrollTop;
      let moving = false;

      const move = e => {
        const dx = e.clientX - x, dy = e.clientY - y;
        if (!moving) {
          if (Math.abs(dx) < STILL && Math.abs(dy) < STILL) return;
          moving = true;
          area.setPointerCapture(down.pointerId);
          area.classList.add('panning');
        }
        area.scrollLeft = left - dx;
        area.scrollTop = top - dy;
      };
      const up = () => {
        area.removeEventListener('pointermove', move);
        area.removeEventListener('pointerup', up);
        area.removeEventListener('pointercancel', up);
        area.classList.remove('panning');
        if (!moving) return;
        // The click this release may fire belongs to the drag, not to whatever is under the pointer.
        dragged = true;
        setTimeout(() => { dragged = false; }, 0);
      };
      area.addEventListener('pointermove', move);
      area.addEventListener('pointerup', up);
      area.addEventListener('pointercancel', up);
    });

    // Caught on the way down, before the page's own click handlers or a link see it.
    area.addEventListener('click', e => {
      if (!dragged) return;
      dragged = false;
      e.preventDefault();
      e.stopPropagation();
    }, true);

    // A step drawn as a link would otherwise start the browser's own drag of that link.
    area.addEventListener('dragstart', e => e.preventDefault());
  }
})();
