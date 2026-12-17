// image_pic.js

document.addEventListener('DOMContentLoaded', function () {
    const profileCircle = document.getElementById('profileCircle');
    const dropdownMenu = profileCircle.nextElementSibling;
  
    profileCircle.addEventListener('click', function () {
      const isExpanded = profileCircle.getAttribute('aria-expanded') === 'true';
      profileCircle.setAttribute('aria-expanded', !isExpanded);
      dropdownMenu.style.display = !isExpanded ? 'block' : 'none';
    });
  
    // Close the dropdown if clicked outside
    window.addEventListener('click', function (e) {
      if (!profileCircle.contains(e.target) && !dropdownMenu.contains(e.target)) {
        profileCircle.setAttribute('aria-expanded', 'false');
        dropdownMenu.style.display = 'none';
      }
    });
  });
  