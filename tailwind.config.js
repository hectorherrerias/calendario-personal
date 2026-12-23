// Genera frontend/css/tailwind.css (hay que repetirlo si se usan clases nuevas):
//   npx tailwindcss@3.4.17 -i tailwind.input.css -o frontend/css/tailwind.css --minify
module.exports = {
  content: ['./frontend/index.html', './frontend/js/*.js'],
  darkMode: 'class',
  theme: { extend: { colors: { brand: { 50: '#eef2ff', 100: '#e0e7ff', 500: '#6366f1', 600: '#4f46e5', 700: '#4338ca' } } } }
};
